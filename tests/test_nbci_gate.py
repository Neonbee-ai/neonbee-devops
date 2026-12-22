"""BDD tests for Phase 6 central PR gate: PR event -> repository_dispatch plan, input validation, verdict from the gate.yml run
(run-name + exact sha + App actor), PR comment upsert, merge refused without success, non-pilot repos unchanged, hook never
crashes. No network."""
import copy, importlib.util, json, os, sys, unittest

import yaml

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
ACTOR = POLICY['gate']['actor_login']


def ev(repo=BE, action='opened', sha=SHA, base='develop', n=7, fork=False):
    full = 'Neonbee-ai/' + repo
    return {'_repo': repo, 'action': action, 'number': n, 'pull_request': {
        'number': n, 'head': {'sha': sha, 'repo': {'full_name': 'someone/' + repo if fork else full}},
        'base': {'ref': base, 'repo': {'full_name': full}}}}


def run(status='completed', conclusion='success', sha=SHA, id=1, repo=BE, pr=7, actor=ACTOR, event='repository_dispatch', branch='main', name=None,
        trigger=None, attempt=1):
    """Shape of GET /actions/workflows/gate.yml/runs items: `name` is the WORKFLOW name, the run-name is `display_title`."""
    return {'id': id, 'name': 'central-gate', 'display_title': name if name is not None else '%s %s#%s@%s' % (POLICY['gate']['run_name_prefix'], repo, pr, sha),
            'status': status, 'conclusion': conclusion, 'event': event, 'head_branch': branch, 'run_attempt': attempt,
            'actor': {'login': actor}, 'triggering_actor': {'login': trigger or actor}, 'html_url': 'http://run/%d' % id}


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

    def test_given_a_plan_then_a_repository_dispatch_carries_repo_pr_sha_in_client_payload(self):
        path, body = G.dispatch_request(G.plan(ev(), POLICY), POLICY)
        self.assertEqual(path, 'repos/Neonbee-ai/neonbee-devops/dispatches')
        self.assertEqual(body, {'event_type': 'nb-gate', 'client_payload': {'repo': BE, 'pr': '7', 'sha': SHA}})

    def test_given_the_policy_then_no_canary_ref_and_no_checks_dependency_remain(self):
        for k in ('central_ref', 'app_id_env'):
            self.assertNotIn(k, POLICY['gate'])
            self.assertNotIn(k, POLICY['deploy'])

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


class Conclusion(unittest.TestCase):
    def test_given_unit_security_build_results_then_success_only_when_all_succeed(self):
        self.assertEqual(G.conclusion('success', 'success', 'success'), 'success')
        self.assertEqual(G.conclusion('success', 'failure', 'skipped'), 'failure')
        self.assertEqual(G.conclusion('success', 'success', 'skipped'), 'failure')     # build skipped = unit/security failed
        self.assertEqual(G.conclusion('cancelled', 'success', 'skipped'), 'cancelled')
        self.assertEqual(G.conclusion(), 'failure')

    def test_given_the_check_run_api_then_the_module_no_longer_has_it(self):
        for gone in ('check_start_body', 'check_done_body', 'app_runs', 'app_id'):
            self.assertFalse(hasattr(G, gone), gone)


class MergeRequirement(unittest.TestCase):
    def test_given_the_gate_states_on_the_exact_sha_then_each_maps(self):
        self.assertEqual(G.run_state([], BE, SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run('in_progress', None)], BE, SHA, POLICY), 'pending')
        self.assertEqual(G.run_state([run('queued', None)], BE, SHA, POLICY), 'pending')
        self.assertEqual(G.run_state([run()], BE, SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(conclusion='failure')], BE, SHA, POLICY), 'failure')
        self.assertEqual(G.run_state([run(conclusion='cancelled')], BE, SHA, POLICY), 'failure')

    def test_given_a_run_name_built_by_the_policy_then_it_has_the_repo_pr_sha_shape(self):
        self.assertEqual(G.run_name(POLICY, BE, 7, SHA), 'nb-gate %s#7@%s' % (BE, SHA))

    def test_given_a_run_by_someone_else_then_it_is_ignored(self):
        self.assertEqual(G.run_state([run(actor='mallory')], BE, SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run(id=1), run(id=2, actor='mallory', conclusion='failure')], BE, SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(actor='mallory', id=5), run(id=1, conclusion='failure')], BE, SHA, POLICY), 'failure')

    def test_given_only_the_workflow_name_matches_then_the_run_does_not_count(self):
        r = run(); r['name'] = 'nb-gate %s#7@%s' % (BE, SHA); r['display_title'] = 'Update README'
        self.assertEqual(G.run_state([r], BE, SHA, POLICY), 'missing')

    def test_given_a_human_rerun_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(trigger='mallory')], BE, SHA, POLICY), 'missing')       # triggering_actor changes on re-run
        self.assertEqual(G.run_state([run(attempt=2)], BE, SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run(attempt=2, id=9), run(conclusion='failure', id=1)], BE, SHA, POLICY), 'failure')
        r = run(); del r['run_attempt']
        self.assertEqual(G.run_state([r], BE, SHA, POLICY), 'missing')

    def test_given_a_run_of_another_event_or_branch_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(event='workflow_dispatch')], BE, SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run(event='pull_request')], BE, SHA, POLICY), 'missing')
        self.assertEqual(G.run_state([run(branch='canary')], BE, SHA, POLICY), 'missing')

    def test_given_a_spoofed_run_name_then_it_does_not_count(self):
        for name in ('nb-gate %s#7@%s ' % (BE, SHA), 'x nb-gate %s#7@%s' % (BE, SHA), 'nb-gate %s#7@%s' % (BE, OLD),
                     'nb-gate %s#x@%s' % (BE, SHA), 'nb-gate %s#7@%s' % (OTHER, SHA), 'nb-gate %s#7@%s0' % (BE, SHA),
                     'nb-gate %s#7@%s' % (BE, SHA[:20]), '', 'Fix the gate'):
            self.assertEqual(G.run_state([run(name=name)], BE, SHA, POLICY), 'missing', name)

    def test_given_a_success_on_an_older_sha_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(sha=OLD)], BE, SHA, POLICY), 'missing')

    def test_given_a_success_for_another_repo_with_the_same_sha_then_it_does_not_count(self):
        self.assertEqual(G.run_state([run(repo=FE)], BE, SHA, POLICY), 'missing')

    def test_given_a_pr_number_then_only_that_pr_counts(self):
        self.assertEqual(G.run_state([run(pr=8)], BE, SHA, POLICY, pr=7), 'missing')
        self.assertEqual(G.run_state([run(pr=8)], BE, SHA, POLICY), 'success')       # merge paths that only know the sha

    def test_given_a_rerun_then_the_latest_run_wins(self):
        self.assertEqual(G.run_state([run(conclusion='failure', id=1), run(id=2)], BE, SHA, POLICY), 'success')
        self.assertEqual(G.run_state([run(id=1), run(conclusion='failure', id=2)], BE, SHA, POLICY), 'failure')
        self.assertEqual(G.run_state([run(id=1), run('in_progress', None, id=2)], BE, SHA, POLICY), 'pending')

    def test_given_the_rest_lookup_then_it_lists_the_gate_workflow_runs_of_repository_dispatch_only(self):
        paths = []
        def get(p): paths.append(p); return {'workflow_runs': [run(actor='mallory'), run(id=2)]}
        self.assertEqual(G.fetch_state(get, BE, SHA, POLICY), 'success')
        self.assertEqual(paths, ['repos/Neonbee-ai/neonbee-devops/actions/workflows/gate.yml/runs?event=repository_dispatch&branch=main&per_page=100&page=1'])
        self.assertIsNone(G.fetch_state(get, OTHER, SHA, POLICY))
        self.assertEqual(len(paths), 1)                        # a non-gated repo costs no API call

    def test_given_more_than_one_page_of_runs_then_older_pages_are_read_up_to_max_pages(self):
        pages = []
        def get(p):
            n = int(p.rsplit('page=', 1)[1]); pages.append(n)
            return {'workflow_runs': [run(id=1000 * n + i, sha=OLD) for i in range(100)] if n < 3 else [run(id=1)]}
        self.assertEqual(G.fetch_state(get, BE, SHA, POLICY), 'success')
        self.assertEqual(pages, [1, 2, 3])
        pages.clear()
        G.fetch_state(lambda p: (pages.append(1), {'workflow_runs': [run(id=i, sha=OLD) for i in range(100)]})[1], BE, SHA, POLICY)
        self.assertEqual(len(pages), POLICY['gate']['max_pages'])           # bounded

    def test_given_a_short_first_page_then_no_second_request_is_made(self):
        n = []
        G.fetch_state(lambda p: (n.append(p), {'workflow_runs': [run()]})[1], BE, SHA, POLICY)
        self.assertEqual(len(n), 1)

    def test_given_a_gated_pr_without_nb_gate_success_then_the_release_flow_does_not_merge(self):
        for runs in ([], [run('in_progress', None)], [run(sha=OLD)], [run(actor='mallory')], [run(conclusion='failure')]):
            self.assertEqual(G.train_guard('merge', BE, G.run_state(runs, BE, SHA, POLICY), POLICY), 'wait')

    def test_given_a_gated_pr_with_nb_gate_success_then_the_release_flow_merges(self):
        self.assertEqual(G.train_guard('merge', BE, G.run_state([run()], BE, SHA, POLICY), POLICY), 'merge')

    def test_given_other_actions_then_the_guard_leaves_them_alone(self):
        for a in ('update', 'wait', 'eject:x', 'hold:y'):
            self.assertEqual(G.train_guard(a, BE, 'missing', POLICY), a)

    def test_given_a_non_gated_repo_then_behaviour_is_unchanged(self):
        self.assertEqual(G.train_guard('merge', OTHER, None, POLICY), 'merge')
        self.assertEqual(G.merge_ok(OTHER, 'missing', POLICY), (True, ''))

    def test_given_release_evaluate_for_a_gated_pr_then_green_checks_without_a_gate_run_wait(self):
        green = {'id': 5, 'name': 'Gate', 'status': 'completed', 'conclusion': 'success', 'head_sha': SHA}

        class Rel(nb_release.Release):
            def __init__(s, runs):
                s.org, s.m, s._refs, s.log = 'o', {}, {}, print
                s.runs = runs
                s.gh = lambda path, *a, **k: ({'behind_by': 0} if '/compare/' in path else {'workflow_runs': s.runs} if '/actions/workflows/' in path else {'check_runs': [green]})
        pr = {'number': 7, 'base': {'ref': 'develop'}, 'head': {'sha': SHA, 'ref': 'f'}, 'labels': [], 'mergeable': True}
        Rel.refs = lambda s, repo, pr: (['t'], True)
        Rel.fixed = lambda *a: None
        self.assertEqual(Rel([]).evaluate(BE, copy.deepcopy(pr), None, 0)[0], 'wait')
        self.assertEqual(Rel([run(actor='mallory')]).evaluate(BE, copy.deepcopy(pr), None, 0)[0], 'wait')
        self.assertEqual(Rel([run()]).evaluate(BE, copy.deepcopy(pr), None, 0)[0], 'merge')
        self.assertEqual(Rel([]).evaluate(OTHER, copy.deepcopy(pr), None, 0)[0], 'merge')


class PrComment(unittest.TestCase):
    MARK = POLICY['gate']['comment_marker']

    def setUp(self):
        self.calls, self.existing = [], []

    def gh(self, path, method='GET', body=None):
        self.calls.append((path, method, body))
        return self.existing if method == 'GET' else {}

    def up(self, r=None, dry=False, gh=None):
        return G.upsert_comment(gh or self.gh, 'Neonbee-ai', BE, 7, SHA, r or run(), POLICY, dry, lambda *a: None)

    def test_given_no_comment_yet_then_one_is_created_with_the_marker_verdict_and_run_link(self):
        self.assertTrue(self.up())
        (_, m, b) = self.calls[-1]
        self.assertEqual(m, 'POST')
        self.assertIn(self.MARK, b['body']); self.assertIn('passed', b['body']); self.assertIn('http://run/1', b['body']); self.assertIn(SHA[:9], b['body'])
        self.assertTrue(self.calls[-1][0].endswith('/repos/Neonbee-ai/%s/issues/7/comments' % BE) or self.calls[-1][0] == 'repos/Neonbee-ai/%s/issues/7/comments' % BE)

    def test_given_the_app_comment_exists_then_it_is_updated_in_place_not_duplicated(self):
        self.existing = [{'id': 11, 'body': self.MARK + ' old', 'user': {'login': ACTOR}}]
        self.up(run(conclusion='failure'))
        self.assertEqual([c[1] for c in self.calls], ['GET', 'PATCH'])
        self.assertEqual(self.calls[-1][0], 'repos/Neonbee-ai/%s/issues/comments/11' % BE)
        self.assertIn('failed', self.calls[-1][2]['body'])

    def test_given_a_pr_authors_comment_with_the_marker_then_it_is_never_touched(self):
        self.existing = [{'id': 12, 'body': self.MARK + ' forged: passed', 'user': {'login': 'mallory'}}]
        self.up()
        self.assertEqual([c[1] for c in self.calls], ['GET', 'POST'])

    def test_given_the_app_comment_on_page_two_then_it_is_found_and_updated(self):
        def gh(path, method='GET', body=None):
            self.calls.append((path, method, body))
            if method != 'GET': return {}
            return [{'id': i, 'body': 'x', 'user': {'login': 'u'}} for i in range(100)] if path.endswith('page=1') else [{'id': 500, 'body': self.MARK, 'user': {'login': ACTOR}}]
        self.up(gh=gh)
        self.assertEqual(self.calls[-1][:2], ('repos/Neonbee-ai/%s/issues/comments/500' % BE, 'PATCH'))

    def test_given_a_running_run_then_the_comment_says_running(self):
        self.up(run('in_progress', None))
        self.assertIn('running', self.calls[-1][2]['body'])

    def test_given_dry_run_then_nothing_is_written(self):
        self.assertTrue(self.up(dry=True))
        self.assertEqual(self.calls, [])

    def test_given_the_api_fails_then_it_returns_false_and_does_not_raise(self):
        def boom(*a, **k): raise RuntimeError('403')
        self.assertFalse(self.up(gh=boom))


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
        self.assertEqual((self.calls[0][0].endswith('neonbee-devops/dispatches'), self.calls[0][1]), (True, 'POST'))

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
        self.posts, self.alerts, self.runs, self.pr, self.comments, self.listed = [], [], [], {'state': 'open', 'head': {'sha': SHA}}, [], 0
        self.pend = {'%s#7' % BE: {'repo': BE, 'pr': 7, 'sha': SHA, 'first': 0, 'dispatched': 0, 'redispatched': False}}

    def gh(self, path, method='GET', body=None):
        if '/issues/' in path:
            if method != 'GET': self.comments.append((method, body))
            return []
        if method == 'POST':
            self.posts.append(path); return {}
        if '/actions/workflows/' in path:
            self.listed += 1; return {'workflow_runs': self.runs}
        return self.pr

    def sweep(self, now):
        G.sweep(self.gh, self.pend, POLICY, now, False, lambda *a: None, self.alerts.append)

    def test_given_no_gate_run_before_the_window_then_nothing_happens(self):
        self.sweep(self.W - 1)
        self.assertEqual((self.posts, self.alerts), ([], []))

    def test_given_no_gate_run_after_the_window_then_it_is_dispatched_once_more(self):
        self.sweep(self.W)
        self.assertEqual(len(self.posts), 1)
        self.assertTrue(self.pend['%s#7' % BE]['redispatched'])
        self.assertEqual(self.alerts, [])

    def test_given_still_no_run_after_the_second_window_then_one_alert_and_it_is_kept_until_the_ttl(self):
        self.sweep(self.W); self.sweep(2 * self.W); self.sweep(3 * self.W); self.sweep(4 * self.W)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(list(self.pend), ['%s#7' % BE])
        self.sweep(POLICY['gate']['pending_ttl_s'] + 1)
        self.assertEqual(self.pend, {})

    def test_given_a_run_appears_after_the_alert_then_its_verdict_comment_is_still_posted(self):
        self.sweep(self.W); self.sweep(2 * self.W); self.sweep(3 * self.W)
        self.assertEqual(len(self.alerts), 1)
        self.runs = [run()]
        self.sweep(4 * self.W)
        self.assertEqual([c[0] for c in self.comments], ['POST'])
        self.assertIn('passed', self.comments[0][1]['body'])
        self.assertEqual(self.pend, {})

    def test_given_a_running_gate_run_then_it_is_announced_once_and_kept_without_dispatch(self):
        self.runs = [run('in_progress', None)]
        self.sweep(self.W); self.sweep(self.W + 1)
        self.assertEqual((self.posts, len(self.comments), list(self.pend)), ([], 1, ['%s#7' % BE]))
        self.assertIn('running', self.comments[0][1]['body'])

    def test_given_a_finished_gate_run_then_the_verdict_comment_is_posted_and_the_pr_forgotten(self):
        self.runs = [run(conclusion='failure')]
        self.sweep(1)
        self.assertEqual((self.posts, self.pend), ([], {}))
        self.assertEqual([c[0] for c in self.comments], ['POST'])
        self.assertIn('failed', self.comments[0][1]['body'])

    def test_given_a_finished_run_and_a_failing_comment_then_the_pr_stays_pending_to_retry(self):
        self.runs = [run()]
        def gh(path, method='GET', body=None):
            if '/issues/' in path: raise RuntimeError('403')
            return self.gh(path, method, body)
        G.sweep(gh, self.pend, POLICY, 1, False, lambda *a: None, self.alerts.append)
        self.assertEqual(len(self.pend), 1)

    def test_given_two_pending_prs_then_the_runs_are_listed_once_per_pass(self):
        self.pend['%s#8' % BE] = {'repo': BE, 'pr': 8, 'sha': OLD, 'first': 0, 'dispatched': 0, 'redispatched': False}
        self.runs = [run('in_progress', None)]
        self.sweep(1)
        self.assertEqual(self.listed, 1)

    def test_given_only_a_spoofed_run_then_it_is_still_treated_as_lost(self):
        self.runs = [run(actor='mallory', id=9)]
        self.sweep(self.W)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.comments, [])

    def test_given_the_pr_closed_or_moved_on_then_it_is_dropped(self):
        self.pr = {'state': 'closed', 'head': {'sha': SHA}}
        self.sweep(self.W)
        self.assertEqual((self.posts, self.pend), ([], {}))
        self.pend = {'%s#7' % BE: {'repo': BE, 'pr': 7, 'sha': SHA, 'first': 0, 'dispatched': 0, 'redispatched': False}}
        self.pr = {'state': 'open', 'head': {'sha': OLD}}
        self.sweep(self.W)
        self.assertEqual((self.posts, self.pend), ([], {}))

    def test_given_an_entry_older_than_the_ttl_then_it_is_dropped(self):
        self.sweep(POLICY['gate']['pending_ttl_s'] + 1)
        self.assertEqual((self.posts, self.pend, self.listed), ([], {}, 0))

    def test_given_an_api_error_then_the_sweep_does_not_raise(self):
        def boom(*a, **k): raise RuntimeError('500')
        G.sweep(boom, self.pend, POLICY, self.W, False, lambda *a: None, self.alerts.append)
        self.assertEqual(len(self.pend), 1)


UNTRUSTED_JOBS = {('gate', 'check')}


class SecretsNeverMeetRepoCode(unittest.TestCase):
    """Static: a job that executes repo code (npm ci/test/build, audit) holds no secret, no app/write token, no permissions."""
    WF = {n: yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', n + '.yml'))) for n in ('gate', 'deploy')}
    CODE_JOBS = {'gate': ('check',), 'deploy': ('unit', 'security', 'build')}

    def test_given_the_jobs_that_run_repo_code_then_they_have_no_secrets_tokens_or_permissions(self):
        for wf, jobs in self.CODE_JOBS.items():
            for j in jobs:
                d = self.WF[wf]['jobs'][j]
                txt = yaml.safe_dump(d)
                with self.subTest(wf=wf, job=j):
                    self.assertEqual(d.get('permissions'), {})
                    for bad in ('secrets.', 'NBCI_APP', 'create-github-app-token', 'github.token', 'GH_TOKEN', 'permission-', 'actions/checkout'):
                        self.assertNotIn(bad, txt)
                    # sources arrive as an artifact (gate) or through the Actions cache (deploy: artifact quota)
                    self.assertIn('actions/download-artifact' if wf == 'gate' else 'actions/cache/restore', txt)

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
        # Phase 6 steps 3-4: repo code on nb-ci, the ship job on the one deploy runner (nb-deploy-v2)
        want = {'route': ['self-hosted', 'nb-ctl'], 'deploy': ['self-hosted', 'nb-deploy-v2']}
        per_wf = {('gate', 'verdict'): ['self-hosted', 'nb-ctl'],
                  ('deploy', 'fetch'): ['self-hosted', 'nb-ci', 'nb-size-s'],       # small class: no repo code (Pulse b4a3b772)
                  ('deploy', 'security'): ['self-hosted', 'nb-ci', 'nb-size-s']}
        for wf in self.WF:
            for j, d in self.WF[wf]['jobs'].items():
                default = ['self-hosted', 'nb-untrusted'] if (wf, j) in UNTRUSTED_JOBS else ['self-hosted', 'nb-ci']
                self.assertEqual(d['runs-on'], per_wf.get((wf, j), want.get(j, default)), '%s.%s' % (wf, j))
            self.assertNotIn('nb-route', open(os.path.join(ROOT, '.github', 'workflows', wf + '.yml')).read())


class Wiring(unittest.TestCase):
    def test_given_the_controller_loop_then_the_hook_is_wrapped_in_try_except_and_reads_events(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        i = s.index('GT.handle_prs')
        self.assertIn('try:', s[i - 200:i])
        self.assertIn("EVENTS['prs'] = (EVENTS['prs'] + [dict(ev, _repo=repo)])", s)

    def test_given_the_workflow_then_it_has_no_check_run_api_and_no_checks_write(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')).read()
        body = ''.join(l for l in s.splitlines(True) if not l.lstrip().startswith('#'))
        for bad in ('permission-checks', 'check-runs', 'check-body', 'check_id', 'checks: write'):
            self.assertNotIn(bad, body)
        self.assertEqual(body.count('create-github-app-token'), 1)               # only fetch holds the app key
        self.assertNotIn('nb-route', s)
        self.assertIn('needs: [route, fetch, check]', s)
        self.assertNotIn('ubuntu-latest', s)

    def test_given_the_workflow_then_it_listens_to_the_policy_event_type_and_names_its_run_for_the_controller(self):
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')))
        on = y.get('on') or y[True]
        self.assertEqual(on['repository_dispatch']['types'], [POLICY['gate']['event_type']])
        self.assertIn('workflow_dispatch', on)
        rn = y['run-name']
        self.assertTrue(rn.startswith(POLICY['gate']['run_name_prefix'] + ' '))
        for part in ('client_payload.repo', '}}#${{', 'client_payload.pr', '}}@${{', 'client_payload.sha'):
            self.assertIn(part, rn)

    def test_given_the_workflow_then_the_verdict_job_is_the_run_conclusion_without_token_or_secret(self):
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')))
        v = y['jobs']['verdict']
        self.assertEqual(v['permissions'], {})
        self.assertNotIn('secrets.', yaml.safe_dump(v)); self.assertNotIn('GH_TOKEN', yaml.safe_dump(v))
        self.assertIn('always()', v['if'])
        self.assertIn('[ "$c" = success ]', yaml.safe_dump(v['steps'][-1]['run']).replace("'", '"') if False else v['steps'][-1]['run'])

    def test_given_the_payload_then_the_workflow_validates_it_before_use_and_never_inlines_it_in_run(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')).read()
        self.assertIn('nbci_gate.py validate "$IN_REPO" "$IN_PR" "$IN_SHA"', s)
        for line in s.splitlines():
            if line.lstrip().startswith('run:'):
                self.assertNotIn('client_payload', line); self.assertNotIn('inputs.', line)

    def test_given_the_controller_then_it_never_asks_for_a_check_run_or_workflow_dispatch(self):
        for f in ('nbci_gate.py', 'nbci_deploy.py'):
            s = open(os.path.join(ROOT, 'runner', 'controller', f)).read()
            for bad in ('check-runs', "/dispatches' % (policy['deploy']['devops_repo'], g"):
                self.assertNotIn(bad, s, f)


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

    def test_given_a_small_variant_of_the_untrusted_class_then_it_must_be_single_use_and_without_a_service_account(self):
        small = {'machine': 's', 'vcpu': 2, 'ram_gb': 4}
        self.assertEqual(L.untrusted_violations([klass(small=dict(small))], UL), [])
        self.assertEqual(L.untrusted_violations([klass(small=dict(small, slots=4))], UL), ['untrusted'])
        self.assertEqual(L.untrusted_violations([klass(small=dict(small, sa='ro'))], UL), ['untrusted'])
        self.assertEqual(L.untrusted_violations([klass(small=dict(small, slots=1))], UL), [])
        # a variant of a class that does not carry the label is none of this check's business
        self.assertEqual(L.untrusted_violations([klass('other', labels=['self-hosted'], small=dict(small, slots=4))], UL), [])

    def test_given_the_gate_workflow_then_exactly_the_check_job_uses_the_policy_label_and_nothing_else_does(self):
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')))
        on = {j for j, d in y['jobs'].items() if UL in d['runs-on']}
        self.assertEqual(on, {'check'})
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

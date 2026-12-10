"""BDD tests: push catch-up. A push is the only trigger of a central deploy and is never redelivered, so when the webhook
receiver is down a merge is never deployed (2026-12-10: so360-accounting-be develop at 14:00 UTC). The controller now
reconciles live repo@branch heads against the last sha it dispatched. No network."""
import copy, json, os, sys, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'alert-relay'))
os.environ.setdefault('DRY_RUN', '1')
import nbci  # noqa: E402
import nbci_deploy as D  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
OLD, NEW, OTHER = 'a' * 40, 'b' * 40, 'c' * 40
BE, FE, DRYREPO = 'so360-maintenance-be', 'so360-help-fe', 'so360-inventory-be'
NOW = 1_800_000_000


def pol():
    """Two live repos on develop (BE, FE); DRYREPO is a pilot repo that is dry-run only; main is never live."""
    p = copy.deepcopy(POLICY)
    d = p['deploy']
    d.update({'mode': 'live', 'live_repos': [BE, FE], 'central_pilot': [BE, FE, DRYREPO],
              'central_branches': ['develop', 'main'], 'live_branches': ['develop']})
    for r in (BE, FE):
        d['services'].setdefault(r, {})['old_deploy_disabled'] = True
    d['services'].get(DRYREPO, {}).pop('old_deploy_disabled', None)
    return p


class FakeGh:
    def __init__(self, heads, low=False, post_error=None):
        self.heads, self.is_low, self.post_error = heads, low, post_error
        self.gets, self.posts = [], []

    def __call__(self, path, method='GET', body=None):
        if method == 'POST':
            self.posts.append((path, body))
            if self.post_error:
                raise self.post_error
            return None
        self.gets.append(path)
        repo = path.split('/')[2]
        v = self.heads[repo]
        if isinstance(v, Exception):
            raise v
        return {'ref': 'refs/heads/develop', 'object': {'sha': v, 'type': 'commit'}}

    def low(self):
        return self.is_low


def run(gh, last, seen=None, dry=False, policy=None):
    logs = []
    seen = {} if seen is None else seen
    missed = D.catchup(gh, policy or pol(), 'Neonbee-ai', last, seen, NOW, dry, lambda *a: logs.append(a))
    return missed, logs, seen


class Reconcile(unittest.TestCase):
    def test_given_no_stored_sha_when_reconciled_then_the_head_is_recorded_as_baseline_and_nothing_is_dispatched(self):
        gh, last = FakeGh({BE: NEW, FE: NEW}), {}
        missed, logs, _ = run(gh, last)
        self.assertEqual((missed, gh.posts), ([], []))
        self.assertEqual(last, {BE + '@develop': NEW, FE + '@develop': NEW})

    def test_given_the_head_equals_the_last_dispatched_sha_when_reconciled_then_nothing_is_dispatched(self):
        gh = FakeGh({BE: OLD, FE: OLD})
        missed, _, _ = run(gh, {BE + '@develop': OLD, FE + '@develop': OLD})
        self.assertEqual((missed, gh.posts), ([], []))

    def test_given_a_new_head_never_dispatched_when_reconciled_then_it_is_dispatched_once(self):
        gh, last = FakeGh({BE: NEW, FE: OLD}), {BE + '@develop': OLD, FE + '@develop': OLD}
        missed, _, _ = run(gh, last)
        self.assertEqual([(p['repo'], p['branch'], p['sha']) for p in missed], [(BE, 'develop', NEW)])
        self.assertEqual([b['client_payload'] for _, b in gh.posts], [{'repo': BE, 'sha': NEW, 'branch': 'develop'}])
        self.assertEqual(last[BE + '@develop'], NEW)

    def test_given_a_missed_head_was_dispatched_when_reconciled_again_then_it_is_not_dispatched_a_second_time(self):
        gh, last = FakeGh({BE: NEW, FE: OLD}), {BE + '@develop': OLD, FE + '@develop': OLD}
        run(gh, last)
        missed, _, _ = run(gh, last)
        self.assertEqual((missed, len(gh.posts)), ([], 1))

    def test_given_the_webhook_already_dispatched_the_head_when_reconciled_then_it_is_not_dispatched_again(self):
        gh, last, seen = FakeGh({BE: NEW, FE: OLD}), {BE + '@develop': OLD, FE + '@develop': OLD}, {}
        D.handle_pushes(gh, [{'_repo': BE, 'ref': 'refs/heads/develop', 'before': OLD, 'after': NEW}], pol(), seen, NOW, False, lambda *a: None, last)
        missed, _, _ = run(gh, last, seen)
        self.assertEqual((missed, len(gh.posts)), ([], 1))

    def test_given_the_catchup_dispatched_a_head_when_its_late_webhook_arrives_then_it_is_not_dispatched_again(self):
        gh, last = FakeGh({BE: NEW, FE: OLD}), {BE + '@develop': OLD, FE + '@develop': OLD}
        _, _, seen = run(gh, last)
        done = D.handle_pushes(gh, [{'_repo': BE, 'ref': 'refs/heads/develop', 'after': NEW}], pol(), seen, NOW + 60, False, lambda *a: None, last)
        self.assertEqual((done, len(gh.posts)), ([], 1))

    def test_given_dry_run_repos_and_never_live_branches_when_reconciled_then_they_are_not_looked_up_or_dispatched(self):
        gh = FakeGh({BE: NEW, FE: NEW, DRYREPO: NEW})
        run(gh, {BE + '@develop': OLD, FE + '@develop': OLD, DRYREPO + '@develop': OLD, BE + '@main': OLD})
        self.assertEqual(sorted(p.split('/')[2] for p in gh.gets), sorted([BE, FE]))
        self.assertTrue(all(p.endswith('/git/ref/heads/develop') for p in gh.gets))
        self.assertNotIn(DRYREPO, [b['client_payload']['repo'] for _, b in gh.posts])

    def test_given_the_policy_then_only_live_repo_branch_pairs_are_targets(self):
        self.assertEqual(D.catchup_targets(pol()), [(BE, 'develop'), (FE, 'develop')])

    def test_given_an_api_error_for_one_repo_when_reconciled_then_the_others_are_still_dispatched(self):
        gh = FakeGh({BE: RuntimeError('502'), FE: NEW})
        missed, logs, _ = run(gh, {BE + '@develop': OLD, FE + '@develop': OLD})
        self.assertEqual([p['repo'] for p in missed], [FE])
        self.assertIn('push catch-up: head lookup failed', [l[0] for l in logs])

    def test_given_a_malformed_head_answer_when_reconciled_then_that_repo_is_skipped(self):
        gh = FakeGh({BE: 'not-a-sha', FE: OLD})
        last = {BE + '@develop': OLD, FE + '@develop': OLD}
        missed, _, _ = run(gh, last)
        self.assertEqual((missed, last[BE + '@develop']), ([], OLD))

    def test_given_the_dispatch_fails_when_reconciled_then_the_last_sha_is_kept_so_the_next_reconcile_retries(self):
        gh, last, seen = FakeGh({BE: NEW, FE: OLD}, post_error=RuntimeError('403')), {BE + '@develop': OLD, FE + '@develop': OLD}, {}
        missed, _, _ = run(gh, last, seen)
        self.assertEqual((missed, last[BE + '@develop'], seen), ([], OLD, {}))

    def test_given_a_dry_run_controller_when_a_head_was_missed_then_it_logs_and_posts_nothing(self):
        gh = FakeGh({BE: NEW, FE: OLD})
        missed, logs, _ = run(gh, {BE + '@develop': OLD, FE + '@develop': OLD}, dry=True)
        self.assertEqual((len(missed), gh.posts), (1, []))
        self.assertIn('DRY central deploy', [l[0] for l in logs])

    def test_given_two_live_pairs_when_reconciled_then_exactly_one_api_read_per_pair(self):
        gh = FakeGh({BE: OLD, FE: OLD})
        run(gh, {BE + '@develop': OLD, FE + '@develop': OLD})
        self.assertEqual(len(gh.gets), 2)


class Action(unittest.TestCase):
    def test_given_no_last_sha_then_baseline(self):
        self.assertEqual(D.catchup_action(None, NEW), 'baseline')

    def test_given_the_same_sha_then_none(self):
        self.assertEqual(D.catchup_action(NEW, NEW), 'none')

    def test_given_a_different_sha_then_dispatch(self):
        self.assertEqual(D.catchup_action(OLD, NEW), 'dispatch')

    def test_given_a_webhook_push_dispatched_then_the_last_sha_is_recorded(self):
        last = {}
        D.handle_pushes(FakeGh({}), [{'_repo': BE, 'ref': 'refs/heads/develop', 'after': NEW}], pol(), {}, NOW, True, lambda *a: None, last)
        self.assertEqual(last, {BE + '@develop': NEW})


class CompareGh(FakeGh):
    """FakeGh plus the compare API: `status` is the answer for last...sha (or an Exception to raise)."""
    def __init__(self, status, heads=None):
        super().__init__(heads or {})
        self.status = status

    def __call__(self, path, method='GET', body=None):
        if '/compare/' in path:
            self.gets.append(path)
            if isinstance(self.status, Exception):
                raise self.status
            return {'status': self.status, 'commits': []}
        return super().__call__(path, method, body)


def push(sha, before):
    return {'_repo': BE, 'ref': 'refs/heads/develop', 'before': before, 'after': sha}


class LateOlderPush(unittest.TestCase):
    """Review F2: the catch-up deployed head NEW, then a delayed webhook for an OLDER sha arrives. It must not roll
    live code back nor move deploy_last backwards; the normal path costs no extra API call."""

    def go(self, gh, p, last):
        logs = []
        done = D.handle_pushes(gh, [p], pol(), {}, NOW, False, lambda *a: logs.append(a), last)
        return done, logs

    def test_given_the_catchup_deployed_the_head_when_a_late_webhook_for_an_older_sha_arrives_then_it_is_not_dispatched(self):
        gh, last = CompareGh('behind'), {BE + '@develop': NEW}
        done, logs = self.go(gh, push(OLD, OTHER), last)
        self.assertEqual(done, [])
        self.assertEqual(gh.posts, [])
        self.assertEqual(last, {BE + '@develop': NEW})
        self.assertEqual(gh.gets, ['repos/Neonbee-ai/%s/compare/%s...%s?per_page=1' % (BE, NEW, OLD)])
        self.assertIn('older than the head already dispatched', logs[0][0])

    def test_given_a_normal_push_on_top_of_the_last_dispatched_sha_then_it_is_dispatched_with_no_extra_api_call(self):
        gh, last = CompareGh(RuntimeError('must not be called')), {BE + '@develop': OLD}
        done, _ = self.go(gh, push(NEW, OLD), last)
        self.assertEqual([d['sha'] for d in done], [NEW])
        self.assertEqual(gh.gets, [])
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(last, {BE + '@develop': NEW})

    def test_given_a_newer_push_whose_parent_was_missed_when_compared_ahead_then_it_is_dispatched(self):
        gh, last = CompareGh('ahead'), {BE + '@develop': OLD}
        done, _ = self.go(gh, push(NEW, OTHER), last)
        self.assertEqual([d['sha'] for d in done], [NEW])
        self.assertEqual(last, {BE + '@develop': NEW})

    def test_given_a_force_push_that_rewrote_history_when_compared_diverged_then_it_is_dispatched(self):
        gh, last = CompareGh('diverged'), {BE + '@develop': OLD}
        done, _ = self.go(gh, push(NEW, OTHER), last)
        self.assertEqual([d['sha'] for d in done], [NEW])
        self.assertEqual(len(gh.posts), 1)
        self.assertEqual(last, {BE + '@develop': NEW})

    def test_given_the_compare_call_fails_then_nothing_is_dispatched_and_the_catchup_can_still_deploy_the_head(self):
        gh, last, seen = CompareGh(RuntimeError('GET compare -> 502')), {BE + '@develop': OLD}, {}
        done = D.handle_pushes(gh, [push(NEW, OTHER)], pol(), seen, NOW, False, lambda *a: None, last)
        self.assertEqual(done, [])
        self.assertEqual(gh.posts, [])
        self.assertEqual(last, {BE + '@develop': OLD})
        self.assertNotIn('%s@develop@%s' % (BE, NEW), seen)       # not burnt: the catch-up may dispatch it
        gh2 = FakeGh({BE: NEW, FE: OLD})
        missed, _, _ = run(gh2, {BE + '@develop': OLD, FE + '@develop': OLD}, seen)
        self.assertEqual([m['sha'] for m in missed], [NEW])

    def test_given_an_unknown_compare_answer_then_it_fails_safe_and_nothing_is_dispatched(self):
        gh, last = CompareGh(None), {BE + '@develop': OLD}
        done, _ = self.go(gh, push(NEW, OTHER), last)
        self.assertEqual(done, [])
        self.assertEqual(last, {BE + '@develop': OLD})

    def test_given_the_catchup_dispatches_a_branch_head_then_no_compare_call_is_made(self):
        gh = CompareGh(RuntimeError('must not be called'), heads={BE: NEW, FE: OLD})
        missed, _, _ = run(gh, {BE + '@develop': OLD, FE + '@develop': OLD})
        self.assertEqual([m['sha'] for m in missed], [NEW])
        self.assertFalse([g for g in gh.gets if '/compare/' in g])


class RerunForbidden(unittest.TestCase):
    """Journal 2026-12-10 18:13:45Z: rerun-failed-jobs -> 403 'Resource not accessible by integration' (the App lacks
    Actions: write on neonbee-devops). The failure is reported once per run and the run is not asked again."""
    E403 = RuntimeError('POST https://api.github.com/repos/Neonbee-ai/neonbee-devops/actions/runs/77/rerun-failed-jobs -> 403 '
                        '{"message":"Resource not accessible by integration"}')

    def setUp(self):
        self.tm = mock.patch.object(nbci, 'teams').start()
        self.addCleanup(mock.patch.stopall)

    def test_given_the_app_lacks_actions_write_when_a_rerun_is_refused_then_one_notice_names_the_run_and_permission(self):
        st = {'alerted': {}}
        gh = FakeGh({}, post_error=self.E403)
        self.assertFalse(nbci.rerun_failed(gh, st, 'neonbee-devops', 77, 'preemption'))
        self.assertFalse(nbci.rerun_failed(gh, st, 'neonbee-devops', 77, 'preemption'))
        self.assertEqual(self.tm.call_count, 1)
        text = self.tm.call_args[0][0]
        for part in ('retry NOT requested', 'neonbee-devops', '77', 'Actions: write'):
            self.assertIn(part, text)

    def test_given_two_refused_runs_then_each_gets_its_own_notice(self):
        st = {'alerted': {}}
        gh = FakeGh({}, post_error=self.E403)
        nbci.rerun_failed(gh, st, 'neonbee-devops', 77, 'preemption')
        nbci.rerun_failed(gh, st, 'neonbee-devops', 78, 'preemption')
        self.assertEqual(self.tm.call_count, 2)

    def test_given_the_rerun_is_accepted_then_it_returns_true_and_sends_no_notice(self):
        gh = FakeGh({})
        self.assertTrue(nbci.rerun_failed(gh, {'alerted': {}}, 'so360-crm-be', 5, 'infra'))
        self.assertEqual(gh.posts, [('repos/%s/so360-crm-be/actions/runs/5/rerun-failed-jobs' % nbci.ORG, {})])
        self.tm.assert_not_called()

    def test_given_another_error_then_it_is_raised_and_no_notice_is_sent(self):
        gh = FakeGh({}, post_error=RuntimeError('POST ... -> 502 bad gateway'))
        with self.assertRaises(RuntimeError):
            nbci.rerun_failed(gh, {'alerted': {}}, 'so360-crm-be', 5, 'infra')
        self.tm.assert_not_called()

    def test_given_the_controller_source_then_both_retry_paths_mark_the_run_before_asking_and_use_the_helper(self):
        src = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        self.assertNotIn("actions/runs/%s/rerun-failed-jobs' % (ORG, f['repo']", src)
        i = src.index("_safe(rerun_failed, gh, st, f['repo'], f['run'], 'preemption')")
        self.assertLess(src.rindex("rel_state['retried'][str(f['run'])] = now", 0, i), i)
        j = src.index("rerun_failed(gh, st, f['repo'], f['run'], 'infra')")
        self.assertLess(src.rindex("rel_state['retried'][str(f['run'])] = now", 0, j), j)


class ControllerWiring(unittest.TestCase):
    PL = {'repo': BE, 'branch': 'develop', 'sha': NEW, 'mode': 'live'}

    def setUp(self):
        nbci.EVENTS.pop('catchup_now', None)
        self.nt = mock.patch.object(nbci, 'notify').start()
        self.cu = mock.patch.object(nbci.D, 'catchup', return_value=[self.PL]).start()

    def tearDown(self):
        mock.patch.stopall(); nbci.EVENTS.pop('catchup_now', None)

    def st(self, last_run=NOW):
        return {'last': {'push_catchup': last_run}}

    def test_given_the_org_scaler_when_called_then_it_never_reconciles(self):
        with mock.patch.object(nbci, 'SCALER', True):
            nbci.EVENTS['catchup_now'] = True
            self.assertEqual(nbci.push_catchup(FakeGh({}), self.st(0), NOW), [])
        self.cu.assert_not_called()

    def test_given_a_low_rate_limit_when_called_then_it_waits_and_keeps_the_pending_request(self):
        nbci.EVENTS['catchup_now'] = True
        self.assertEqual(nbci.push_catchup(FakeGh({}, low=True), self.st(0), NOW), [])
        self.cu.assert_not_called(); self.assertTrue(nbci.EVENTS.get('catchup_now'))

    def test_given_the_interval_is_not_due_and_no_request_when_called_then_nothing_runs(self):
        self.assertEqual(nbci.push_catchup(FakeGh({}), self.st(NOW), NOW), [])
        self.cu.assert_not_called()

    def test_given_a_start_or_receiver_up_request_when_called_then_it_runs_before_the_interval(self):
        nbci.EVENTS['catchup_now'] = True
        nbci.push_catchup(FakeGh({}), self.st(NOW), NOW)
        self.cu.assert_called_once(); self.assertNotIn('catchup_now', nbci.EVENTS)

    def test_given_the_interval_is_due_when_called_then_it_runs(self):
        nbci.push_catchup(FakeGh({}), self.st(NOW - nbci.CATCHUP_S), NOW)
        self.cu.assert_called_once()

    def test_given_a_missed_push_when_dispatched_then_one_teams_notice_names_repo_branch_and_short_sha(self):
        nbci.push_catchup(FakeGh({}), self.st(0), NOW)
        self.nt.assert_called_once()
        text = self.nt.call_args[0][1]
        for s in (BE, 'develop', NEW[:7]):
            self.assertIn(s, text)

    def test_given_nothing_missed_when_reconciled_then_no_notice(self):
        self.cu.return_value = []
        nbci.push_catchup(FakeGh({}), self.st(0), NOW)
        self.nt.assert_not_called()


class StartMessage(unittest.TestCase):
    def test_given_the_receiver_is_up_at_start_then_the_message_says_up(self):
        self.assertIn('webhook receiver up', nbci.start_text('abc1234', 0, True))

    def test_given_the_receiver_is_down_at_start_then_the_message_says_down(self):
        t = nbci.start_text('abc1234', 1, False)
        self.assertIn('webhook receiver DOWN', t); self.assertIn('controller restarted (ref abc1234, DRY_RUN=1', t)


class SourceWiring(unittest.TestCase):
    SRC = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()

    def test_given_a_start_then_a_catchup_is_requested_and_the_message_carries_the_receiver_state(self):
        self.assertIn("EVENTS['catchup_now'] = True         # pushes sent while we were down", self.SRC)
        self.assertIn("start_text(_ref(), DRY, HOOK['up'])", self.SRC)

    def test_given_the_receiver_comes_back_then_a_catchup_is_requested(self):
        i = self.SRC.index("EVENTS['redeliver_now'] = True       # replay")
        self.assertIn("EVENTS['catchup_now'] = True", self.SRC[i:i + 200])

    def test_given_the_tick_then_the_catchup_runs_after_webhook_pushes_inside_the_non_scaler_block(self):
        i, j = self.SRC.index('D.handle_pushes('), self.SRC.index('_safe(push_catchup, gh, st, now)')
        self.assertLess(i, j)
        self.assertIn('if not SCALER:', self.SRC[i - 200:i])

    def test_given_the_policy_then_the_interval_comes_from_it(self):
        self.assertEqual(nbci.CATCHUP_S, nbci.P.get('deploy.catchup_s', nbci.POL))


if __name__ == '__main__':
    unittest.main()

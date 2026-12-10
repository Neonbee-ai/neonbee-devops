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
        D.handle_pushes(gh, [{'_repo': BE, 'ref': 'refs/heads/develop', 'after': NEW}], pol(), seen, NOW, False, lambda *a: None, last)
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

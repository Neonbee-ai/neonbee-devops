"""BDD: the controller follows a main commit only on push/pull_request CI, drift allows the legacy metadata keys,
and every aqa-autofix job that runs npm sets Node up first. No network."""
import json, os, re, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402
import nbci_policy as P  # noqa: E402
import nbci_drift as D  # noqa: E402

EV = P.get('drift.green_events')


def run(event, conclusion='success', status='completed'):
    return {'event': event, 'status': status, 'conclusion': conclusion}


def page(*runs):
    return {'total_count': len(runs), 'workflow_runs': list(runs)}


class CommitGreen(unittest.TestCase):
    def test_given_push_ci_green_and_dispatch_autofix_red_then_the_commit_is_green(self):
        self.assertTrue(L.commit_green(page(run('push'), run('pull_request', 'skipped'), run('repository_dispatch', 'failure')), EV))

    def test_given_a_red_push_run_then_not_green(self):
        self.assertFalse(L.commit_green(page(run('push'), run('push', 'failure')), EV))

    def test_given_a_pending_push_run_then_not_green(self):
        self.assertFalse(L.commit_green(page(run('push'), run('push', None, 'in_progress')), EV))

    def test_given_only_dispatch_schedule_runs_then_not_green(self):
        self.assertFalse(L.commit_green(page(run('repository_dispatch'), run('workflow_dispatch'), run('schedule')), EV))

    def test_given_no_runs_or_no_payload_or_truncated_page_then_not_green(self):
        self.assertFalse(L.commit_green(page(), EV)); self.assertFalse(L.commit_green(None, EV))
        self.assertFalse(L.commit_green({'total_count': 150, 'workflow_runs': [run('push')] * 100}, EV))

    def test_given_policy_then_green_events_are_ci_events_only(self):
        self.assertEqual(set(EV), {'push', 'pull_request'})

    def test_given_updater_and_drift_then_both_use_the_same_event_filtered_check(self):
        for f in ('nbci_update.py', 'nbci_drift.py'):
            s = open(os.path.join(ROOT, 'runner', 'controller', f)).read()
            self.assertIn('commit_green', s); self.assertNotIn('checks_green', s); self.assertIn('actions/runs?head_sha=', s)


class MetadataAllow(unittest.TestCase):
    def test_given_stale_daily_cap_and_runner_boot_keys_then_they_drift_again(self):
        pol = P.get('drift'); boot = open(os.path.join(ROOT, 'runner', 'controller', 'bootstrap.sh')).read()

        class FakeP:
            metadata = lambda s: {'nbci-daily-cap': '40', 'nbci-runner-boot': '60', 'nbci-ref': 'main'}
        self.assertEqual(sorted(i['key'] if isinstance(i, dict) and 'key' in i else str(i) for i in D.check_metadata(FakeP(), pol, boot)).__len__(), 2)

    def test_given_an_unknown_key_then_it_still_drifts(self):
        pol = P.get('drift'); boot = open(os.path.join(ROOT, 'runner', 'controller', 'bootstrap.sh')).read()

        class FakeP:
            metadata = lambda s: {'nbci-max-vms': '9'}
        self.assertEqual(len(D.check_metadata(FakeP(), pol, boot)), 1)


class AutofixWorkflowNode(unittest.TestCase):
    def test_given_a_job_that_runs_npm_then_setup_node_precedes_it(self):
        w = open(os.path.join(ROOT, '.github', 'workflows', 'aqa-autofix.yml')).read()
        jobs = re.split(r'\n  (?=[a-z]+:\n    (?:needs|runs-on))', w)
        npm_jobs = [j for j in jobs if re.search(r'^\s+npm (i|ci)\b', j, re.M)]
        self.assertGreaterEqual(len(npm_jobs), 3)
        for j in npm_jobs:
            self.assertIn('actions/setup-node@', j); self.assertLess(j.index('actions/setup-node@'), re.search(r'^\s+npm (i|ci)\b', j, re.M).start())

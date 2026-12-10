"""BDD tests: the webhook receiver retries its start with backoff instead of staying off (2026-12-10 outage:
a DNS blip at boot left it off for 11 h and every central deploy trigger was refused). No network."""
import os, sys, unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'alert-relay'))
os.environ.setdefault('DRY_RUN', '1')
import nbci  # noqa: E402

NOW = 1_800_000_000


class FakeGcp:
    def __init__(self, fail_times=0):
        self.fail_times, self.calls = fail_times, 0

    def secret(self, name):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise OSError('[Errno -3] Temporary failure in name resolution')
        return 'shh'


class HookRetry(unittest.TestCase):
    def setUp(self):
        self.saved = dict(nbci.HOOK)
        nbci.HOOK.update({'up': False, 'fails': 0, 'next': 0.0})
        self.server = mock.patch.object(nbci.http.server, 'ThreadingHTTPServer')
        self.thread = mock.patch.object(nbci.threading, 'Thread')
        self.set_hook = mock.patch.object(nbci, 'set_hook')
        self.notify = mock.patch.object(nbci, 'notify')
        self.srv, self.thr, self.sh, self.nt = (p.start() for p in (self.server, self.thread, self.set_hook, self.notify))

    def tearDown(self):
        mock.patch.stopall(); nbci.HOOK.clear(); nbci.HOOK.update(self.saved)

    def test_given_the_secret_lookup_works_when_started_then_the_receiver_is_up_and_the_hook_is_set(self):
        st = {'hook_host': 'old'}
        self.assertTrue(nbci.start_hook(None, FakeGcp(), st, NOW))
        self.assertTrue(nbci.HOOK['up']); self.thr.return_value.start.assert_called_once()
        self.sh.assert_called_once(); self.assertNotIn('hook_host', st)

    def test_given_dns_fails_at_boot_when_started_then_it_stays_down_and_a_retry_is_scheduled(self):
        self.assertFalse(nbci.start_hook(None, FakeGcp(fail_times=1), {}, NOW))
        self.assertFalse(nbci.HOOK['up']); self.assertEqual(nbci.HOOK['fails'], 1)
        self.assertEqual(nbci.HOOK['next'], NOW + 15); self.srv.assert_not_called()

    def test_given_a_failed_start_when_called_before_the_retry_time_then_nothing_is_tried(self):
        gcp = FakeGcp(fail_times=1)
        nbci.start_hook(None, gcp, {}, NOW)
        self.assertFalse(nbci.start_hook(None, gcp, {}, NOW + 5)); self.assertEqual(gcp.calls, 1)

    def test_given_a_failed_start_when_retried_after_the_delay_and_dns_is_back_then_it_comes_up(self):
        gcp = FakeGcp(fail_times=1)
        nbci.start_hook(None, gcp, {}, NOW)
        self.assertTrue(nbci.start_hook(None, gcp, {}, NOW + 15)); self.assertTrue(nbci.HOOK['up'])

    def test_given_the_receiver_is_up_when_called_again_then_no_second_server_is_started(self):
        nbci.start_hook(None, FakeGcp(), {}, NOW)
        self.assertTrue(nbci.start_hook(None, FakeGcp(), {}, NOW + 100)); self.srv.assert_called_once()

    def test_given_the_port_bind_fails_when_started_then_it_counts_as_a_failed_start(self):
        self.srv.side_effect = OSError('Address already in use')
        self.assertFalse(nbci.start_hook(None, FakeGcp(), {}, NOW)); self.assertEqual(nbci.HOOK['fails'], 1)
        self.thr.assert_not_called()

    def test_given_three_failed_starts_then_one_alert_is_sent(self):
        gcp = FakeGcp(fail_times=10); t = NOW
        for _ in range(4):
            nbci.start_hook(None, gcp, {}, t); t = nbci.HOOK['next']
        self.assertEqual(self.nt.call_count, 1); self.assertIn('webhook receiver down', self.nt.call_args[0][1])


class RetryDelay(unittest.TestCase):
    def test_given_repeated_failures_then_the_delay_doubles_from_15s(self):
        self.assertEqual([nbci.hook_retry_delay(n) for n in (1, 2, 3, 4)], [15, 30, 60, 120])

    def test_given_many_failures_then_the_delay_is_capped_at_5_min(self):
        self.assertEqual(nbci.hook_retry_delay(50), 300)


class LoopWiring(unittest.TestCase):
    SRC = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()

    def test_given_the_loop_when_the_receiver_is_down_then_it_retries_and_replays_failed_deliveries(self):
        self.assertIn("not HOOK['up'] and start_hook(gh, gcp, st, t)", self.SRC)
        self.assertIn("EVENTS['redeliver_now'] = True       # replay", self.SRC)

    def test_given_the_org_scaler_then_it_never_starts_a_receiver(self):
        self.assertIn("if not SCALER and not HOOK['up']", self.SRC)
        self.assertIn("raise RuntimeError('NBCI_ROLE=org-scaler", self.SRC)

    def test_given_the_policy_then_the_retry_delays_come_from_it(self):
        self.assertEqual((nbci.HOOK_RETRY_MIN_S, nbci.HOOK_RETRY_MAX_S),
                         (nbci.P.get('poll.hook_retry_min_s', nbci.POL), nbci.P.get('poll.hook_retry_max_s', nbci.POL)))


if __name__ == '__main__':
    unittest.main()

"""BDD tests for nb-ci Phase 1 stability (review C1, C7): _safe with non-function callables, idle alert vs boot grace."""
import os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci  # noqa: E402
import nbci_logic as L  # noqa: E402

NOW = 1_800_000_000


class CallableObj:
    """Like nbci_io.GitHub: callable instance, no __name__."""
    def __call__(self, *a): raise RuntimeError('boom')


class SafeWrapper(unittest.TestCase):
    def test_given_a_callable_object_that_raises_when_wrapped_then_it_is_logged_not_raised(self):
        nbci._safe(CallableObj(), 'repos/x/y', 'POST', {})

    def test_given_a_function_that_raises_when_wrapped_then_it_is_logged_not_raised(self):
        def bad(): raise ValueError('x')
        nbci._safe(bad)

    def test_given_a_partial_that_raises_then_cycle_continues(self):
        import functools
        nbci._safe(functools.partial(int, 'nope'))

    def test_given_a_lambda_that_works_then_it_runs(self):
        hit = []
        nbci._safe(lambda: hit.append(1))
        self.assertEqual(hit, [1])


class IdleAlertGrace(unittest.TestCase):
    def vm(self, age, **k): return dict({'status': 'RUNNING', 'slots': 4, 'created': NOW - age}, **k)

    def test_given_a_vm_inside_the_boot_grace_never_busy_then_no_idle_alert(self):
        # idle_s 180 + 120 = 300 s < 900 s boot grace: was a false alert
        self.assertFalse(L.idle_overdue(self.vm(400), None, NOW, L.IDLE_S))

    def test_given_a_vm_past_the_boot_grace_never_busy_then_idle_alert(self):
        self.assertTrue(L.idle_overdue(self.vm(L.NO_JOB_STARTUP_S + 1), None, NOW, L.IDLE_S))

    def test_given_a_vm_that_was_busy_then_idle_past_window_then_alert_regardless_of_age_after_grace(self):
        self.assertTrue(L.idle_overdue(self.vm(5000), NOW - 400, NOW, L.IDLE_S))


if __name__ == '__main__':
    unittest.main()

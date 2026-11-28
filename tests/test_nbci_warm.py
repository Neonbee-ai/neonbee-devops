"""Warm floor (Pulse 73478df2): BDD scenarios for the pure decisions in runner/controller/nbci_logic.py."""
import calendar, json, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'runner', 'controller'))
import nbci_logic as L  # noqa: E402

W = {'class': 'legacy-s', 'count': 1, 'tz_offset_min': 330, 'days': [0, 1, 2, 3, 4, 5], 'start': '09:00', 'end': '21:00'}
MAX_S, ROT = 14400, 5400 + 900


def utc(s):
    return calendar.timegm(__import__('time').strptime(s, '%Y-%m-%d %H:%M'))


def vm(name, created, cls='legacy-s', status='RUNNING'):
    return {'name': name, 'created': created, 'cls': cls, 'status': status}


class WarmWindow(unittest.TestCase):
    def test_given_saturday_1000_ist_then_inside(self):
        self.assertTrue(L.warm_window(utc('2026-11-28 04:30'), W))      # Sat 10:00 IST

    def test_given_0859_ist_then_outside(self):
        self.assertFalse(L.warm_window(utc('2026-11-28 03:29'), W))     # Sat 08:59 IST

    def test_given_2100_ist_then_outside(self):
        self.assertFalse(L.warm_window(utc('2026-11-28 15:30'), W))     # end is exclusive

    def test_given_sunday_noon_ist_then_outside(self):
        self.assertFalse(L.warm_window(utc('2026-11-29 06:30'), W))

    def test_given_count_zero_or_no_config_then_off(self):
        self.assertFalse(L.warm_window(utc('2026-11-28 04:30'), dict(W, count=0)))
        self.assertFalse(L.warm_window(utc('2026-11-28 04:30'), {}))


class WarmOn(unittest.TestCase):
    def test_given_flag_on_inside_window_then_on(self):
        self.assertTrue(L.warm_on(utc('2026-11-28 04:30'), W, 'on\n'))

    def test_given_flag_off_inside_window_then_off(self):
        self.assertFalse(L.warm_on(utc('2026-11-28 04:30'), W, 'off'))

    def test_given_stuck_on_flag_outside_window_then_off(self):
        self.assertFalse(L.warm_on(utc('2026-11-28 16:00'), W, 'on'))

    def test_given_missing_flag_file_then_off(self):
        self.assertEqual(L.read_flag('/nonexistent/warm'), '')
        self.assertFalse(L.warm_on(utc('2026-11-28 04:30'), W, L.read_flag('/nonexistent/warm')))


class WarmKeepAndWant(unittest.TestCase):
    now = 100000

    def test_given_no_warm_vm_then_buy_one(self):
        self.assertEqual(L.warm_want([], W, self.now, MAX_S, ROT), 1)

    def test_given_fresh_warm_vm_then_buy_none_and_keep_it(self):
        v = [vm('a', self.now - 600)]
        self.assertEqual(L.warm_want(v, W, self.now, MAX_S, ROT), 0)
        self.assertEqual(L.warm_keep(v, W), {'a'})

    def test_given_warm_vm_near_refill_close_then_buy_replacement(self):
        self.assertEqual(L.warm_want([vm('a', self.now - (MAX_S - ROT) - 1)], W, self.now, MAX_S, ROT), 1)

    def test_given_replacement_exists_then_only_youngest_kept(self):
        v = [vm('old', self.now - 9000), vm('new', self.now - 60)]
        self.assertEqual(L.warm_keep(v, W), {'new'})

    def test_given_other_class_or_stopped_or_builder_then_ignored(self):
        v = [vm('g', self.now, cls='gate'), vm('t', self.now, status='TERMINATED'), dict(vm('b', self.now), builder=True)]
        self.assertEqual(L.warm_keep(v, W), set())
        self.assertEqual(L.warm_want(v, W, self.now, MAX_S, ROT), 1)


class WarmExempt(unittest.TestCase):
    def test_given_kept_vm_idle_then_not_deleted(self):
        self.assertIsNone(L.warm_exempt('idle 200s', 'a', {'a'}))
        self.assertIsNone(L.warm_exempt('no job 900s after boot', 'a', {'a'}))

    def test_given_kept_vm_past_lifetime_or_stopped_then_still_deleted(self):
        self.assertTrue(L.warm_exempt(L.LIFETIME + ' (240 min)', 'a', {'a'}))
        self.assertTrue(L.warm_exempt('stopped (TERMINATED): disk still bills', 'a', {'a'}))

    def test_given_not_kept_vm_idle_then_deleted(self):
        self.assertEqual(L.warm_exempt('idle 200s', 'b', {'a'}), 'idle 200s')


class WarmGuard(unittest.TestCase):
    def test_given_idle_warm_vm_then_never_churn_or_excess(self):
        now = 100000
        v = [dict(vm('a', now - 3600), slots=2, slot_names={})]
        since = {'legacy-s': now - 600}
        self.assertIsNone(L.churn_verdict(v, {}, {}, since, now, 300, 8, 0, {'a'}))
        self.assertEqual(L.excess_idle_vms(v, {}, {}, now, 8, 0, {'a'}), [])

    def test_given_same_vm_not_kept_then_guard_still_reaps(self):
        now = 100000
        v = [dict(vm('a', now - 3600), slots=2, slot_names={})]
        self.assertEqual([x['name'] for x in L.excess_idle_vms(v, {}, {}, now, 8, 0)], ['a'])


class WarmConfig(unittest.TestCase):
    def test_given_canonical_config_then_warm_class_exists_and_is_spot_small(self):
        cfg = json.load(open(os.path.join(os.path.dirname(__file__), '..', 'ci', 'runner-labels.json')))
        w = cfg['warm']
        byname = {c['name']: c for c in cfg['classes'] + L.size_variants(cfg['classes'])}
        c = byname[w['class']]
        self.assertEqual((c['machine'], c['spot'], w['count']), ('e2-standard-2', True, 1))


if __name__ == '__main__':
    unittest.main()

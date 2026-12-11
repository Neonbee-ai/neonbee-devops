"""BDD tests for class-aware serve marks (Pulse b4a3b772). Pure logic, no network.

2026-12-04 08:58:31: two neonbee-devops `fetch` jobs (nb-auto -> gate class) waited while their gate VMs were
refused for room; a legacy-prod-s VM (slots=2) bought later in the same pass popped BOTH their ids from the flat
serve list, so they counted as served, the controller wanted 0 VMs for them and they waited until the stuck-job
sweep at 09:15:34 (job 144934574490 of run 47301626046). A create may only mark jobs of its own class, and only
when that create succeeds."""
import json, os, re, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from std_classes import with_std, DEPLOY, PROD as STD_PROD, DEPLOY_LABELS, PROD_LABELS  # noqa: E402

CFG = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
CLS = [{k: v for k, v in c.items() if k != 'small'} for c in with_std(CFG['classes'])]
BY = {c['name']: c for c in CLS}
NOW = 1_800_000_000
GATE = ['self-hosted', 'nb-auto']
PROD = PROD_LABELS    # synthetic standard class (tests/std_classes.py): Phase 6 step 7 removed lane-prod
ROUTE = ['self-hosted', 'nb-route']


def jobs(n, labels, start=1, age=60):
    return [{'id': i, 'labels': labels, 'created': NOW - age} for i in range(start, start + n)]


class ServePlanByClass(unittest.TestCase):
    def test_given_gate_jobs_and_a_prod_job_then_the_prod_vm_never_carries_the_gate_ids(self):
        # given two queued gate jobs (ids 1, 2) and one legacy-prod job (id 10), as at 08:58 on 2026-12-04
        waiting = jobs(2, GATE) + jobs(1, PROD, start=10)
        want = L.plan_packed(waiting, {}, CLS)
        # when the creates are paired with jobs
        out, per = L.serve_plan(want, waiting, {}, NOW, CLS)
        # then each create carries only its own class's jobs
        pairs = {(c['name'], tuple(ids)) for c, ids in zip(out, per)}
        self.assertEqual(pairs, {('legacy-prod', (10,)), ('gate', (1,)), ('gate', (2,))})

    def test_given_more_gate_creates_than_gate_jobs_then_the_extra_creates_are_dropped(self):
        waiting = jobs(1, GATE)
        out, per = L.serve_plan([BY['gate']] * 3, waiting, {}, NOW, CLS)
        self.assertEqual(([c['name'] for c in out], per), (['gate'], [[1]]))

    def test_given_a_create_of_a_class_with_no_queued_job_then_it_is_dropped(self):
        out, per = L.serve_plan([BY['legacy-prod']], jobs(2, GATE), {}, NOW, CLS)
        self.assertEqual((out, per), ([], []))

    def test_given_jobs_served_inside_the_window_then_no_create_is_kept_for_them(self):
        served = {'1': NOW - 60}
        out, per = L.serve_plan([BY['gate']], jobs(1, GATE), served, NOW, CLS)
        self.assertEqual((out, per), ([], []))

    def test_given_a_mark_older_than_the_window_then_the_job_is_open_again(self):
        served = {'1': NOW - L.SERVE_WINDOW_S}
        out, per = L.serve_plan([BY['gate']], jobs(1, GATE), served, NOW, CLS)
        self.assertEqual(per, [[1]])

    def test_given_a_packed_vm_then_one_create_carries_up_to_its_slot_count(self):
        prod = BY['legacy-prod']
        waiting = jobs(prod['slots'] + 1, PROD)
        out, per = L.serve_plan([prod, prod], waiting, {}, NOW, CLS)
        self.assertEqual([len(ids) for ids in per], [prod['slots'], 1])

    def test_given_a_small_variant_then_it_serves_its_base_class_jobs(self):
        small = dict(BY['legacy-prod'], name='legacy-prod' + L.SMALL_SUFFIX, size_of='legacy-prod', slots=2)
        out, per = L.serve_plan([small], jobs(3, PROD), {}, NOW, CLS)
        self.assertEqual(per, [[1, 2]])

    def test_given_a_controller_job_past_the_spill_time_then_its_spill_class_serves_it(self):
        spill = L.spill_class(ROUTE, CLS)
        waiting = jobs(1, ROUTE, age=L.ROUTE_SPILL_S + 1)
        out, per = L.serve_plan([spill], waiting, {}, NOW, CLS)
        self.assertEqual(per, [[1]])

    def test_given_an_nb_ctl_job_then_no_vm_serves_it_even_past_the_spill_time(self):
        spill = L.spill_class(ROUTE, CLS)
        out, per = L.serve_plan([spill], jobs(1, ['self-hosted', 'nb-ctl'], age=L.ROUTE_SPILL_S + 600), {}, NOW, CLS)
        self.assertEqual((out, per), ([], []))


class DemandClass(unittest.TestCase):
    def test_given_a_gate_job_then_its_demand_is_the_gate_class(self):
        self.assertEqual(L.demand_class(jobs(1, GATE)[0], CLS, NOW)['name'], 'gate')

    def test_given_a_job_no_class_covers_then_there_is_no_demand(self):
        self.assertIsNone(L.demand_class({'id': 1, 'labels': ['macOS'], 'created': NOW}, CLS, NOW))


class ControllerWiring(unittest.TestCase):
    SRC = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()

    def test_given_the_controller_then_it_pairs_creates_with_serve_plan(self):
        self.assertIn('L.serve_plan(want, buy, served, now, classes)', self.SRC)      # buy = waiting after the contabo-first overflow gate

    def test_given_the_controller_then_no_flat_serve_list_is_popped_across_creates(self):
        self.assertIsNone(re.search(r'serve_ids\.pop', self.SRC))

    def test_given_a_successful_create_then_only_its_own_ids_are_marked(self):
        self.assertIn('for jid in serve_for[i]: served[str(jid)] = now', self.SRC)

    def test_given_warm_floor_vms_then_they_carry_no_job_ids(self):
        self.assertIn('serve_for = [[] for _ in range(nw)] + serve_for', self.SRC)


if __name__ == '__main__':
    unittest.main()

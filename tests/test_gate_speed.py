"""BDD tests for the central PR gate speed target (plan metric "PR gate <= 10 min", Pulse b4a3b772).

Incident 2026-12-03, gate run 47162533043 (so360-help-fe#23): 31 min, ~25 of them queueing for VMs.
1. Five sequential VM-backed jobs (fetch, unit || security, build, verdict), each on its own fresh single-use Spot VM:
   ~3 min create + boot per job, four boots in series even with free room.
2. room=15 with reserve_deploy_vcpu 8 left 7 vCPU for an 8-vCPU untrusted VM from 17:34 to 17:41 while the packed
   Spot legacy lane, ranked before the gate in plan_packed, bought an 8-vCPU legacy VM at 17:32:16.
Pure logic + static workflow checks, no network."""
import json, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from std_classes import with_std, DEPLOY, PROD as STD_PROD, DEPLOY_LABELS, PROD_LABELS  # noqa: E402

CFG = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
BY = {c['name']: c for c in with_std(CFG['classes'])}
CLS = [{k: v for k, v in c.items() if k != 'small'} for c in with_std(CFG['classes'])]
RESERVE = CFG['quota']['reserve_deploy_vcpu']
UNTRUSTED_JOB = ['self-hosted', 'nb-untrusted']
LEGACY_JOB = ['self-hosted', 'runner-vm']


def buy(want, free, spend='ok'):
    """The create loop of nbci.tick (room in vCPU only): returns the class names bought, in order."""
    held, out = 0, []
    for c in want:
        if free >= c['vcpu'] and L.may_start(c, spend, free, RESERVE, held):
            out.append(c['name']); free -= c['vcpu']
        else:
            held += L.gate_hold(c, spend, True)
    return out


@unittest.skipUnless(__import__('importlib').util.find_spec('yaml'), 'pyyaml not installed')
class GateWorkflowShape(unittest.TestCase):
    def setUp(self):
        import yaml
        self.jobs = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'gate.yml')))['jobs']

    def test_given_a_gate_run_then_pr_code_runs_on_exactly_one_untrusted_vm(self):
        untrusted = [j for j, d in self.jobs.items() if 'nb-untrusted' in d['runs-on']]
        self.assertEqual(untrusted, ['check'])

    def test_given_a_gate_run_then_at_most_two_jobs_boot_a_spot_vm(self):
        vm_jobs = [j for j, d in self.jobs.items() if 'nb-ctl' not in d['runs-on']]
        self.assertLessEqual(len(vm_jobs), 2, vm_jobs)

    def test_given_the_verdict_then_it_runs_on_the_controller_without_token_or_repo_code(self):
        import yaml
        v = self.jobs['verdict']
        self.assertEqual(v['runs-on'], ['self-hosted', 'nb-ctl'])
        self.assertEqual(v['permissions'], {})
        txt = yaml.safe_dump(v)
        for bad in ('secrets.', 'GH_TOKEN', 'npm ', 'working-directory: app', 'download-artifact'):
            self.assertNotIn(bad, txt)

    def test_given_the_check_job_then_security_unit_and_build_all_run_and_security_first(self):
        names = [s.get('name', '') for s in self.jobs['check']['steps']]
        i_sec = next(i for i, n in enumerate(names) if n.startswith('Dependency audit'))
        i_unit = names.index('Install and run unit tests')
        i_build = next(i for i, n in enumerate(names) if n.startswith('Build (check only'))
        self.assertLess(i_sec, i_unit); self.assertLess(i_unit, i_build)
        runs = '\n'.join(s.get('run', '') for s in self.jobs['check']['steps'])
        for must in ('npm audit --audit-level=critical --omit=dev', 'gitleaks detect', 'npm test --if-present', 'npm run build'):
            self.assertIn(must, runs)
        for s in self.jobs['check']['steps']:         # no step may swallow a failure: every one gates the verdict
            self.assertNotIn('continue-on-error', s)

    def test_given_the_check_job_then_the_verdict_needs_it(self):
        self.assertEqual(self.jobs['verdict']['needs'], ['route', 'fetch', 'check'])
        self.assertEqual(self.jobs['check']['needs'], ['route', 'fetch'])


class GateBeforeLegacyBacklog(unittest.TestCase):
    def test_given_gate_and_legacy_jobs_waiting_then_the_gate_vm_is_planned_before_the_legacy_vm(self):
        want = L.plan_packed([{'id': 1, 'labels': LEGACY_JOB}, {'id': 2, 'labels': UNTRUSTED_JOB}], {}, CLS)
        names = [c['name'] for c in want]
        self.assertLess(names.index('untrusted'), names.index('legacy'), names)

    def test_given_a_deploy_job_waiting_then_deploy_still_ranks_first(self):
        want = L.plan_packed([{'id': 1, 'labels': UNTRUSTED_JOB}, {'id': 2, 'labels': DEPLOY_LABELS}], {}, CLS)
        self.assertEqual(want[0]['name'], 'deploy')

    def test_given_the_incident_room_then_the_gate_vm_is_bought_and_the_legacy_vm_is_not(self):
        # 2026-12-03 17:32: 19 vCPU free (room=11 after the legacy VM), one untrusted + one legacy VM wanted
        want = L.plan_packed([{'id': 1, 'labels': LEGACY_JOB}, {'id': 2, 'labels': UNTRUSTED_JOB}], {}, CLS)
        self.assertEqual(buy(want, 19), ['untrusted'])

    def test_given_a_refused_gate_vm_then_the_legacy_lane_leaves_its_room_free(self):
        # 2026-12-03 17:34-17:41: room=15, reserve 8: the gate VM is refused, so no legacy VM may eat into the 15
        self.assertFalse(L.may_start(BY['legacy'], 'ok', 23, RESERVE, held_for_gate=8))
        self.assertTrue(L.may_start(BY['legacy'], 'ok', 24, RESERVE, held_for_gate=8))

    def test_given_no_gate_waiting_then_the_legacy_lane_keeps_its_room(self):
        self.assertTrue(L.may_start(BY['legacy'], 'ok', 16, RESERVE))
        self.assertEqual(buy([BY['legacy'], BY['legacy']], 32), ['legacy', 'legacy'])

    def test_given_the_spend_cap_then_a_refused_gate_holds_nothing_back(self):
        self.assertEqual(L.gate_hold(BY['untrusted'], 'capped', True), 0)
        self.assertEqual(buy([BY['untrusted'], BY['legacy']], 16, spend='capped'), ['legacy'])

    def test_given_a_gate_refused_for_minutes_or_image_then_it_holds_nothing_back(self):
        self.assertEqual(L.gate_hold(BY['untrusted'], 'ok', False), 0)

    def test_given_a_refused_legacy_or_deploy_vm_then_it_holds_nothing_back(self):
        self.assertEqual(L.gate_hold(BY['legacy'], 'ok', True), 0)
        self.assertEqual(L.gate_hold(BY['deploy'], 'ok', True), 0)

    def test_given_held_room_then_deploy_and_gate_ignore_the_hold(self):
        self.assertTrue(L.may_start(BY['deploy'], 'ok', 8, RESERVE, held_for_gate=8))
        self.assertTrue(L.may_start(BY['untrusted'], 'ok', 16, RESERVE, held_for_gate=8))

    def test_given_the_controller_loop_then_it_passes_the_hold_to_may_start(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        self.assertIn("L.may_start(c, spend, cap['vcpu'], reserve, held)", s)
        self.assertIn('held += L.gate_hold(c, spend,', s)


if __name__ == '__main__':
    unittest.main()

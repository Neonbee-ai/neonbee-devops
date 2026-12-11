"""BDD tests for the nbci org-scaler (NBCI_ROLE=org-scaler): a second, scale-only instance that serves another
GitHub org (Moonhive-Pvt-Ltd) without touching the main Neonbee instance's VMs, runners or org state (no network)."""
import importlib, json, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CTL = os.path.join(ROOT, 'runner', 'controller')
sys.path.insert(0, CTL)
import nbci_logic as L  # noqa: E402

MH = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels-moonhive.json')))
MAIN = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
SRC = open(os.path.join(CTL, 'nbci.py')).read()
BOOT = open(os.path.join(CTL, 'bootstrap.sh')).read()
SCALER_ENV = {'NBCI_ROLE': 'org-scaler', 'ORG': 'Moonhive-Pvt-Ltd', 'NBCI_STEM': 'nbmh',
              'NBCI_DEFAULT_CLASS': 'moonhive', 'NBCI_POLL_WINDOW_H': '720'}


def load_nbci(env):
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        sys.modules.pop('nbci', None)
        return importlib.import_module('nbci')
    finally:
        for k, v in old.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        sys.modules.pop('nbci', None)


class MoonhiveClasses(unittest.TestCase):
    def test_given_a_moonhive_job_when_matched_then_the_moonhive_class_serves_it(self):
        c = L.class_for(['self-hosted', 'ci', 'moonhive'], MH['classes'])
        self.assertEqual(c['name'], 'moonhive')
        self.assertTrue({'self-hosted', 'Linux', 'X64', 'ci', 'moonhive'} <= set(c['labels']))

    def test_given_a_neonbee_job_when_matched_then_the_moonhive_config_never_serves_it(self):
        for labels in (['self-hosted', 'nb-auto'], ['self-hosted', 'runner-vm'], ['self-hosted', 'nb-deploy-v2']):
            self.assertIsNone(L.class_for(labels, MH['classes']))

    def test_given_a_moonhive_job_when_matched_against_the_main_config_then_no_neonbee_class_serves_it(self):
        self.assertIsNone(L.class_for(['self-hosted', 'ci', 'moonhive'], MAIN['classes']))

    def test_given_the_moonhive_class_then_it_is_packed_spot_without_service_account(self):
        c = MH['classes'][0]
        self.assertTrue(L.packed(c))             # stock ubuntu + slots.sh: per-slot tool cache (#206)
        self.assertTrue(c['spot'])
        self.assertEqual(L.service_accounts(c, 'p'), [])
        self.assertEqual(c['priority'], 1)       # never takes Neonbee's deploy reserve
        self.assertLessEqual(c['vcpu'], 2)       # small: fits beside Neonbee CI in the shared 32 vCPU
        self.assertTrue(L.may_start(c, 'ok', 4, MH['quota']['reserve_deploy_vcpu']))
        self.assertFalse(L.may_start(c, 'ok', 3, MH['quota']['reserve_deploy_vcpu']))   # never the last vCPUs
        self.assertFalse(L.may_start(c, 'capped', 32, MH['quota']['reserve_deploy_vcpu']))


class ScalerIsolation(unittest.TestCase):
    def test_given_no_role_when_loaded_then_the_main_instance_is_unchanged(self):
        n = load_nbci({})
        self.assertFalse(n.SCALER)
        self.assertEqual((n.STEM, n.DEFAULT_CLS, n.POLL_WINDOW_S, n.ORG), ('nbci', 'gate', 7200, 'Neonbee-ai'))

    def test_given_the_scaler_env_when_loaded_then_it_has_its_own_stem_and_org(self):
        n = load_nbci(SCALER_ENV)
        self.assertTrue(n.SCALER)
        self.assertEqual((n.STEM, n.DEFAULT_CLS, n.ORG), ('nbmh', 'moonhive', 'Moonhive-Pvt-Ltd'))
        self.assertEqual(n.POLL_WINDOW_S, 720 * 3600)   # a re-run never moves pushed_at

    def test_given_scaler_vm_names_then_the_main_sweeper_and_stale_logic_never_match_them(self):
        vm = {'name': 'nbmh-moonhive-1128101010123ab', 'status': 'RUNNING', 'created': 0, 'labels': {'nbmh': '1'}}
        self.assertIsNone(L.sweep_verdict(vm, [], 10 ** 9, L.IDLE_S, L.NO_JOB_STARTUP_S, 7200))
        self.assertFalse(L.stale_runner({'name': 'nbmh-moonhive-x-s1-a', 'status': 'offline', 'busy': False}, set()))
        self.assertFalse(L.orphan_disk({'name': 'nbmh-x', 'labels': {'nbmh': '1'}, 'creationTimestamp': '2020-01-01T00:00:00Z'},
                                       10 ** 10, 'nbci'))

    def test_given_the_scaler_then_it_skips_every_project_or_org_wide_side_effect(self):
        for guard in ("if gce_ok and not SCALER and every(st, 'sweep'",
                      "if gce_ok and not SCALER and every(st, 'aqa-reap'",
                      "every(st, 'autoqa', 120, now) and gce_ok and not SCALER",
                      "if E('TRAIN_REPOS') and not SCALER",
                      "if not SCALER and RUNNER_BOOT != 'startup' and every(st, 'image_check'",
                      "not SCALER and every(st, 'dns'",
                      "if DRY or HANDS_OFF or SCALER:",
                      "for f in ([] if SCALER else failed):",
                      "raise RuntimeError('NBCI_ROLE=org-scaler",
                      "None if DRY or SCALER else gcp.storage_upload"):
            self.assertIn(guard, SRC)

    def test_given_the_scaler_disk_sweep_then_it_deletes_only_its_own_labelled_disks(self):
        self.assertIn("(not SCALER or d.get('labels', {}).get(STEM) == '1')", SRC)


class ScalerUnit(unittest.TestCase):
    def test_given_bootstrap_then_the_unit_is_off_unless_metadata_turns_it_on(self):
        self.assertIn('NBMH=$(attr nbci-moonhive || echo off)', BOOT)
        self.assertIn('DRY_RUN=$([ "$NBMH" = on ] && echo 0 || echo 1)', BOOT)
        self.assertIn('systemctl disable --now nbci-moonhive', BOOT)

    def test_given_bootstrap_then_the_token_comes_from_secret_manager_not_disk(self):
        self.assertIn('GH_TOKEN_SECRET=nbci-moonhive-gh-token', BOOT)
        env = BOOT.split('cat > /etc/nbci-moonhive.env <<ENV', 1)[1].split('\nENV\n', 1)[0]
        self.assertNotIn('GH_APP_', env)
        self.assertNotIn('GH_TOKEN_FILE', env)
        self.assertNotIn('TRAIN_REPOS', env)
        self.assertIn('STATE_FILE=/var/lib/nbci-moonhive/state.json', env)
        self.assertIn('STALE_RUNNER_PREFIXES=nbmh-', env)


if __name__ == '__main__':
    unittest.main()

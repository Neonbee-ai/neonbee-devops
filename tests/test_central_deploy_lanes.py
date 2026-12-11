"""BDD tests: central-deploy's short jobs run on the 2-vCPU small class (Pulse b4a3b772, owner decision 2026-12-04).

2026-12-04: every central-deploy job but route/deploy asked for an 8-vCPU c2d gate VM; fetch (avg 10 s) and security
(avg 7 s) then waited 15-30 min for one of the ~2 gate VMs the 32-vCPU quota allows after the 8-vCPU deploy reserve.
fetch and security run no repo code and need no npm cache, so they move to nb-size-s (e2-standard-2, Spot).
Kept: route on the controller runners (no VM, no boot), unit + build on gate (jest/tsc on real repos: no memory
evidence that 2 vCPU / 8 GB is enough), deploy on the non-Spot nb-deploy lane (policy vm.standard_classes: a
preemption must not cut a deploy; its deploy-s variant is already right-sized)."""
import json, os, re, sys, unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402

WF_PATH = os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')
WF = yaml.safe_load(open(WF_PATH))['jobs']
WF_TEXT = open(WF_PATH).read()
CFG = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
CLASSES = CFG['classes']
POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
# live quota 2026-12-04 09:53Z: CPUS_ALL_REGIONS limit 32, the e2-micro controller holds 2 vCPU + 1 IP
QUOTA = {'CPUS_ALL_REGIONS': (32, 2), 'CPUS': (200, 2), 'IN_USE_ADDRESSES': (8, 1),
         'INSTANCES': (24, 1), 'SSD_TOTAL_GB': (500, 10), 'MAX_VCPU': (32, 0)}


def class_of(job):
    return L.class_for(WF[job]['runs-on'], CLASSES)['name']


class EachJobResolvesToItsClass(unittest.TestCase):
    def test_given_fetch_then_it_runs_on_the_small_class(self):
        self.assertEqual(class_of('fetch'), 'small')

    def test_given_security_then_it_runs_on_the_small_class(self):
        self.assertEqual(class_of('security'), 'small')

    def test_given_build_then_it_runs_on_the_packed_class_not_the_one_job_per_vm_gate_class(self):
        self.assertEqual(class_of('build'), 'legacy')

    def test_given_unit_then_it_runs_on_the_packed_class_not_the_one_job_per_vm_gate_class(self):
        self.assertEqual(class_of('unit'), 'legacy')

    def test_given_route_then_it_stays_on_the_controller_runners(self):
        self.assertEqual(class_of('route'), 'control')

    def test_given_deploy_then_it_runs_only_on_the_dedicated_deploy_runner_never_a_bought_vm(self):
        # Phase 6 step 3: the ship job holds the deploy keys, so it runs on ctl-deploy-1 (nb-deploy-v2, controller VM,
        # user deployer, no sudo). No VM class carries nb-deploy-v2: the controller never buys a VM for it.
        self.assertEqual(WF['deploy']['runs-on'], ['self-hosted', 'nb-deploy-v2'])
        self.assertIsNone(L.class_for(WF['deploy']['runs-on'], CLASSES))
        self.assertIn('nb-deploy-v2', CFG['ci_labels'])

    def test_given_the_repo_code_jobs_then_they_run_on_nb_ci(self):
        for job in ('fetch', 'unit', 'security', 'build'):
            with self.subTest(job=job):
                self.assertIn('nb-ci', WF[job]['runs-on'])
                self.assertNotIn('nb-auto', WF[job]['runs-on'])


class SmallClassFitsTheJobs(unittest.TestCase):
    def test_given_the_small_class_then_it_is_a_2_vcpu_spot_vm(self):
        c = next(c for c in CLASSES if c['name'] == 'small')
        self.assertEqual((c['vcpu'], c['spot'], L.slots_of(c)), (2, True, 1))

    def test_given_the_jobs_moved_to_small_then_none_runs_repo_code_or_needs_the_npm_cache(self):
        for job in ('fetch', 'security'):
            txt = yaml.safe_dump(WF[job])
            with self.subTest(job=job):
                for bad in ('npm ci', 'npm test', 'npm run', 'npm install', 'NB_NPM_CACHE', 'gsutil'):
                    self.assertNotIn(bad, txt)

    def test_given_any_vm_class_then_its_boot_installs_the_tools_these_jobs_use(self):
        # one provision.sh for every class (nbci.py create_vm); fetch: git tar python3, security: node + gitleaks
        prov = open(os.path.join(ROOT, 'runner', 'image', 'provision.sh')).read()
        for tool in ('git', 'rsync', 'python3', 'openssh-client', 'nodejs', 'gitleaks'):
            self.assertIn(tool, prov)
        src = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        self.assertNotRegex(src, r"provision\.sh.*c\['name'\]")


class TenRunsArithmetic(unittest.TestCase):
    """10 runs dispatched together: how many of their short jobs can hold a VM at once (vCPU only)."""

    def started(self, cls_name, n):
        c = next(c for c in CLASSES if c['name'] == cls_name)
        cap, k = L.capacity(QUOTA, {}, CFG['quota'].get('reserve_aqa')), 0
        for _ in range(n):
            if not (L.fits(c, cap) and L.may_start(c, 'ok', cap['vcpu'], CFG['quota']['reserve_deploy_vcpu'])):
                break
            cap = L.take(c, cap); k += 1
        return k, cap

    def test_given_gate_class_then_only_two_short_jobs_run_at_once(self):
        k, cap = self.started('gate', 10)
        self.assertEqual(k, 2)                      # 30 free - 8 reserve = 22 -> 2 x 8 vCPU

    def test_given_small_class_then_ten_short_jobs_fit_by_vcpu_and_keep_the_deploy_reserve(self):
        c = next(c for c in CLASSES if c['name'] == 'small')
        cap = L.capacity(dict(QUOTA, IN_USE_ADDRESSES=(100, 1)), {}, CFG['quota'].get('reserve_aqa'))
        left = cap['vcpu'] - 10 * c['vcpu']
        self.assertGreaterEqual(left, CFG['quota']['reserve_deploy_vcpu'])   # 30 - 20 = 10 >= 8

    def test_given_todays_ip_quota_then_external_ips_cap_small_vms_at_seven(self):
        k, _ = self.started('small', 10)
        self.assertEqual(k, 7)                      # IN_USE_ADDRESSES 8, controller holds 1 (owner: quota)


class SecretsRuleIntact(unittest.TestCase):
    BODY = ''.join(l for l in WF_TEXT.splitlines(True) if not l.lstrip().startswith('#'))

    def test_given_the_workflow_then_the_secrets_context_is_never_dumped_or_indexed(self):
        self.assertNotRegex(self.BODY, r'toJSON\(\s*secrets\s*\)')
        self.assertNotRegex(self.BODY, r'secrets\s*\[')

    def test_given_the_small_class_jobs_then_security_holds_no_secret(self):
        self.assertNotIn('secrets.', yaml.safe_dump(WF['security']))

    def test_given_fetch_then_its_secrets_are_the_app_key_and_named_public_values_only(self):
        names = set(re.findall(r'secrets\.([A-Z0-9_]+)', yaml.safe_dump(WF['fetch'])))
        allowed = {'NBCI_APP_PRIVATE_KEY'} | {n for n in names if n.startswith(('SUPABASE_URL', 'SUPABASE_ANON_KEY', 'VITE_'))}
        self.assertEqual(names, allowed)


if __name__ == '__main__':
    unittest.main()

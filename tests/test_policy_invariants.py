"""ci/policy.json is the single source for every CI/AutoQA lifecycle, time and cost value (user decisions 2026-12-01).

Given the policy file, when it is loaded, then the user's decisions hold (idle <= 180 s, no warm pool, every VM class
has a hard life, one budget, no Mac Mini / Contabo / ubuntu-latest) and every consumer (nbci controller, guard, AQA
VM body, scripts) reads exactly the policy value, never its own literal or env default."""
import json, os, re, subprocess, sys, unittest

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
CTL = os.path.join(ROOT, 'runner', 'controller')
sys.path.insert(0, CTL)
POLICY_PATH = os.path.join(ROOT, 'ci', 'policy.json')
SCHEMA_PATH = os.path.join(ROOT, 'ci', 'policy.schema.json')
POLICY = json.load(open(POLICY_PATH))


def _validate(v, s, path='$'):
    """Minimal JSON-Schema subset (type, required, properties, additionalProperties, items, minimum, maximum,
    enum, const, maxItems, minProperties, pattern, propertyNames): the runner has no jsonschema package."""
    errs = []
    t = s.get('type')
    types = {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'integer': int, 'number': (int, float)}
    if t:
        ok = any(isinstance(v, types[x]) and not (x in ('integer', 'number') and isinstance(v, bool))
                 for x in (t if isinstance(t, list) else [t]))
        if not ok:
            return ['%s: expected %s' % (path, t)]
    if 'const' in s and v != s['const']:
        errs.append('%s: must be %r' % (path, s['const']))
    if 'enum' in s and v not in s['enum']:
        errs.append('%s: not in %r' % (path, s['enum']))
    if isinstance(v, str) and 'pattern' in s and not re.search(s['pattern'], v):
        errs.append('%s: does not match %s' % (path, s['pattern']))
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        if 'minimum' in s and v < s['minimum']:
            errs.append('%s: < %s' % (path, s['minimum']))
        if 'maximum' in s and v > s['maximum']:
            errs.append('%s: > %s' % (path, s['maximum']))
    if isinstance(v, list):
        if 'maxItems' in s and len(v) > s['maxItems']:
            errs.append('%s: > %d items' % (path, s['maxItems']))
        for i, x in enumerate(v):
            errs += _validate(x, s.get('items', {}), '%s[%d]' % (path, i))
    if isinstance(v, dict):
        for k in s.get('required', []):
            if k not in v:
                errs.append('%s: missing %s' % (path, k))
        props = s.get('properties', {})
        for k in v:
            if 'propertyNames' in s:
                errs += _validate(k, s['propertyNames'], '%s.<key %s>' % (path, k))
        for k, x in v.items():
            if k in props:
                errs += _validate(x, props[k], path + '.' + k)
            elif s.get('additionalProperties') is False:
                errs.append('%s: unknown key %s' % (path, k))
            elif isinstance(s.get('additionalProperties'), dict):
                errs += _validate(x, s['additionalProperties'], path + '.' + k)
    return errs


class PolicySchema(unittest.TestCase):
    def test_given_policy_then_it_matches_its_schema(self):
        self.assertEqual(_validate(POLICY, json.load(open(SCHEMA_PATH))), [])

    def test_given_schema_then_an_unknown_or_warm_key_is_rejected(self):
        s = json.load(open(SCHEMA_PATH))
        self.assertTrue(_validate(dict(POLICY, warm={'count': 1}), s))
        self.assertTrue(_validate(dict(POLICY, vm=dict(POLICY['vm'], warm_count=1)), s))
        self.assertTrue(_validate(dict(POLICY, vm=dict(POLICY['vm'], idle_delete_s=300)), s))


class UserDecisions(unittest.TestCase):
    def test_given_idle_delete_then_at_most_180_s(self):
        self.assertLessEqual(POLICY['vm']['idle_delete_s'], 180)

    def test_given_policy_then_no_warm_key_anywhere(self):
        self.assertNotIn('warm', json.dumps(POLICY).lower())
        for f in ('runner-labels.json', 'runner-labels-moonhive.json', 'aqa.json'):
            self.assertNotIn('"warm"', open(os.path.join(ROOT, 'ci', f)).read(), f)

    def test_given_policy_then_no_night_train_key(self):
        self.assertNotRegex(json.dumps(POLICY).lower(), r'night|"nt_|train')

    def test_given_every_vm_class_then_it_has_a_hard_life(self):
        m = POLICY['vm']['max_run_s']
        self.assertEqual(set(m), {'job_vm', 'packed_vm', 'aqa_vm', 'builder'})
        self.assertEqual(m['packed_vm'], 14400)   # user decision 2026-12-02
        self.assertEqual(m['aqa_vm'], 3600)
        self.assertTrue(all(isinstance(v, int) and 0 < v <= 14400 for v in m.values()), m)

    def test_given_packed_vm_then_a_started_job_finishes_before_the_hard_life(self):
        v = POLICY['vm']
        self.assertGreater(v['max_run_s']['packed_vm'] - v['backstop_s'], v['job_max_s'])

    def test_given_aqa_caps_then_the_global_cap_is_40_and_each_target_gets_a_smaller_share(self):
        a = POLICY['aqa']
        self.assertEqual(a['daily_cap'], 40); self.assertEqual(a['per_target_daily_cap'], 3)
        self.assertLess(a['per_target_daily_cap'], a['daily_cap'])
        self.assertIn('per_target_daily_cap', json.load(open(SCHEMA_PATH))['properties']['aqa']['required'])

    def test_given_budget_then_one_daily_cap_of_4_and_no_sub_budget(self):
        b = POLICY['budget']
        self.assertEqual(b['daily_usd'], 4)
        self.assertEqual(set(k for k in b if not k.startswith('_')), {'daily_usd', 'daily_vm_min'})
        self.assertNotRegex(json.dumps(POLICY).lower(), r'sub_budget|sub-budget')
        self.assertNotIn('sub_budgets', json.load(open(SCHEMA_PATH))['properties']['budget']['properties'])

    def test_given_budget_then_the_daily_vm_minutes_cap_is_600(self):
        # user decision 2026-12-10: GCP is overflow-only behind contabo-ci-*; hard cap back at 600 VM-min/day
        self.assertEqual(POLICY['budget']['daily_vm_min'], 600)

    def test_given_packed_vm_then_it_accepts_jobs_while_one_max_job_can_still_finish(self):
        import nbci_logic as L
        v = POLICY['vm']
        window = v['max_run_s']['packed_vm'] - v['backstop_s'] - v['job_max_s']
        self.assertEqual(window, 8100)
        vm = {'created': 1000}
        c = {'slots': 4}
        self.assertTrue(L.refill_open(vm, c, 1000 + window - 1, L.MAX_VM_S, L.JOB_MAX_S))
        self.assertFalse(L.refill_open(vm, c, 1000 + window, L.MAX_VM_S, L.JOB_MAX_S))

    def test_given_spot_then_only_the_standard_classes_are_not_spot(self):
        self.assertEqual(POLICY['vm']['spot'], 'burst_only')
        for f in ('runner-labels.json', 'runner-labels-moonhive.json'):
            for c in json.load(open(os.path.join(ROOT, 'ci', f)))['classes']:
                if c.get('host') == 'controller':
                    continue
                std = c.get('spot') is False
                self.assertEqual(std, c['name'] in POLICY['vm']['standard_classes'], (f, c['name']))

    def test_given_standard_class_with_a_small_variant_then_the_variant_is_a_standard_class_too(self):
        # drift reads the nb-class label of the VM, which for a small VM is '<class>-s' (Pulse: false 'not Spot' on legacy-prod-s)
        std = set(POLICY['vm']['standard_classes'])
        for f in ('runner-labels.json', 'runner-labels-moonhive.json'):
            for c in json.load(open(os.path.join(ROOT, 'ci', f)))['classes']:
                if c.get('small') and c.get('spot') is False:
                    self.assertIn(c['name'] + '-s', std, (f, c['name']))
                if c.get('small') and c.get('spot') is not False:
                    self.assertNotIn(c['name'] + '-s', std, (f, c['name']))

    def test_given_the_dead_burst_dispatch_then_no_file_or_route_step_refers_to_it(self):
        for f in ('scripts/burst/vm-startup.sh', '.github/workflows/burst-bundle.yml', '.github/workflows/burst-on-label.yml'):
            self.assertFalse(os.path.exists(os.path.join(ROOT, f)), f)
        self.assertNotIn('burst-on-label', open(os.path.join(ROOT, '.github/actions/nb-route/action.yml')).read())
        self.assertNotIn('/dispatches', open(os.path.join(ROOT, '.github/actions/nb-route/action.yml')).read())

    def test_given_startup_grace_then_it_is_documented_and_never_below_the_no_job_target(self):
        v = POLICY['vm']
        self.assertIn('startup_grace_s_comment', v)
        self.assertEqual(v['no_job_grace_s'], 300)
        self.assertGreaterEqual(v['startup_grace_s'], v['no_job_grace_s'])

    def test_given_forbidden_labels_then_mac_mini_is_forbidden(self):
        self.assertIn('macmini', POLICY['forbidden_labels'])

    def test_given_every_job_tier_then_rollback_has_a_timeout(self):
        self.assertGreater(POLICY['timeouts_min']['rollback'], 0)


class LoaderEqualsPolicy(unittest.TestCase):
    """Given the controller modules are imported, then every knob equals the policy value."""

    @classmethod
    def setUpClass(cls):
        import nbci_logic as L
        import nbci_aqa as A
        import nbci_policy as P
        cls.L, cls.A, cls.P = L, A, P

    def test_given_logic_constants_then_equal_policy(self):
        L, v = self.L, POLICY['vm']
        self.assertEqual(L.IDLE_S, v['idle_delete_s'])
        self.assertEqual(L.NO_JOB_S, v['no_job_grace_s'])
        self.assertEqual(L.NO_JOB_STARTUP_S, v['startup_grace_s'])
        self.assertEqual(L.UNREGISTERED_S, v['startup_grace_s'] + v['unregistered_extra_s'])
        self.assertEqual(L.MAX_RUN_S, v['max_run_s']['job_vm'])
        self.assertEqual(L.PACKED_MAX_RUN_S, v['max_run_s']['packed_vm'])
        self.assertEqual(L.MAX_VM_S, v['max_run_s']['packed_vm'] - v['backstop_s'])
        self.assertEqual(L.JOB_MAX_S, v['job_max_s'])
        self.assertEqual(L.AQA_MAX_RUN_S, v['max_run_s']['aqa_vm'])
        self.assertEqual(L.BUILDER_MAX_RUN_S, v['max_run_s']['builder'])
        self.assertEqual(L.IDLE_ALERT_EXTRA_S, v['idle_alert_extra_s'])
        self.assertEqual(L.SERVE_WINDOW_S, POLICY['routing']['serve_window_s'])
        self.assertEqual(L.ROUTE_SPILL_S, POLICY['routing']['route_spill_s'])
        self.assertEqual(L.STUCK_JOB_S, POLICY['routing']['stuck_job_s'])

    def test_given_aqa_then_backoff_and_vm_life_equal_policy(self):
        self.assertEqual(list(self.A.REQUEUE_BACKOFF_MIN), POLICY['aqa']['requeue_backoff_min'])
        b = self.A.vm_body({'service_account': 'a@p.iam', 'startup_script': '#!/bin/bash'}, 'n', 'us-central1-a', [], 'nbci')
        self.assertEqual(b['scheduling']['maxRunDuration']['seconds'], POLICY['vm']['max_run_s']['aqa_vm'])

    def test_given_aqa_json_then_it_holds_no_policy_knob(self):
        a = json.load(open(os.path.join(ROOT, 'ci', 'aqa.json')))
        for k in ('daily_cap', 'per_target_daily_cap', 'max_live', 'max_run_s', 'backstop_s'):
            self.assertNotIn(k, a)

    def test_given_org_scaler_role_then_its_overrides_apply_and_budget_is_the_one_budget(self):
        p = self.P.load(role='org-scaler')
        self.assertEqual(p['poll']['reconcile_s'], 60)
        self.assertEqual(p['poll']['poll_window_h'], 720)
        self.assertEqual(p['vm']['boot'], 'image')
        self.assertEqual(p['budget'], POLICY['budget'])
        self.assertEqual(self.P.load(role='main')['budget'], POLICY['budget'])

    def test_given_two_controller_processes_then_total_spend_gates_at_the_one_cap(self):
        """Main + org-scaler add into one ledger; each gates on the total, so together they stop at $4."""
        import tempfile, nbci_ledger as G, nbci_logic as L
        path = os.path.join(tempfile.mkdtemp(), 'ledger.json')
        cap = POLICY['budget']['daily_usd']
        self.assertEqual(G.add('2026-12-02', 1.5, 30, path), (1.5, 30))       # main
        self.assertEqual(L.spend_state(G.add('2026-12-02', 1.5, 30, path)[0], cap), 'warn50')   # org-scaler sees 3.0
        usd, mins = G.add('2026-12-02', 1.0, 20, path)                          # main again
        self.assertEqual((usd, mins), (4.0, 80))
        self.assertEqual(L.spend_state(usd, cap), 'capped')
        self.assertEqual(G.add('2026-12-03', 0.5, 5, path), (0.5, 5))           # a new UTC day starts at zero

    def test_given_a_role_override_for_an_unknown_key_then_load_fails(self):
        import tempfile
        bad = dict(POLICY, roles={'x': {'vm.nope_s': 1}})
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump(bad, f)
        with self.assertRaises(KeyError):
            self.P.load(f.name, role='x')
        os.unlink(f.name)

    def test_given_env_overrides_then_controller_ignores_them(self):
        """Out-of-git overrides were why fixes reverted: an env value for a policy knob changes nothing."""
        env = dict(os.environ, NB_DAILY_CAP_USD='99', NB_DAILY_VM_MIN='99999', MAX_RUN_S='1', MAX_VM_S='1', JOB_MAX_S='1',
                   IDLE_S='999', AQA_MAX_S='1', POLL_S='1', RECONCILE_S='1', RUNNER_BOOT='image', NBCI_STUCK_JOB_S='1',
                   GUARD_MAX_VMS='99', GUARD_MAX_TRIPS='99', GUARD_TRIP_WINDOW_S='1', GUARD_UNREG_S='1', NBCI_POLL_WINDOW_H='99',
                   HEALTH_MAX_S='1', STALE_EVENT_S='1', REPORT_HOUR_UTC='9', IMAGE_MAX_AGE_D='99', NBCI_ROLE='main')
        code = ('import sys, json; sys.path.insert(0, %r); import nbci as N, nbci_guard as G; '
                'print(json.dumps([N.CAP_USD, N.DAILY_VM_MIN, N.MAX_RUN_S, N.MAX_VM_S, N.JOB_MAX_S, N.IDLE_S, N.AQA_MAX_S, '
                'N.POLL_S, N.RECONCILE_S, N.RUNNER_BOOT, N.STUCK_JOB_S, G.CAP, G.MAX_TRIPS, G.TRIP_WINDOW_S, G.UNREG_S, '
                'N.POLL_WINDOW_S, N.HEALTH_MAX_S, N.STALE_EVENT_S, N.REPORT_HOUR, N.IMAGE_MAX_AGE_D, N.MEM_SAMPLE_S]))') % CTL
        out = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True)
        if out.returncode and 'No module named' in out.stderr:
            self.skipTest(out.stderr.strip().splitlines()[-1])
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        v, p, b, g = POLICY['vm'], POLICY['poll'], POLICY['budget'], POLICY['guard']
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1]), [
            b['daily_usd'], b['daily_vm_min'], v['max_run_s']['job_vm'], v['max_run_s']['packed_vm'] - v['backstop_s'],
            v['job_max_s'], v['idle_delete_s'], v['max_run_s']['aqa_vm'] + v['backstop_s'], p['poll_s'], p['reconcile_s'],
            v['boot'], POLICY['routing']['stuck_job_s'], g['max_vms'], g['max_trips'], g['trip_window_s'],
            v['startup_grace_s'] + v['unregistered_extra_s'], p['poll_window_h'] * 3600, p['health_max_s'],
            p['stale_event_s'], p['report_hour_utc'], v['image_max_age_d'], p['mem_sample_s']])


class ControllerSource(unittest.TestCase):
    """Given the controller source, then no knob is read from env or written as a literal next to its use."""
    SRC = {f: open(os.path.join(CTL, f)).read() for f in ('nbci.py', 'nbci_logic.py', 'nbci_guard.py', 'nbci_aqa.py')}
    KNOB_ENV = ('NB_DAILY_CAP_USD', 'NB_DAILY_VM_MIN', 'MAX_RUN_S', 'MAX_VM_S', 'JOB_MAX_S', 'IDLE_S', 'AQA_MAX_S',
                'POLL_S', 'RECONCILE_S', 'RUNNER_BOOT', 'NBCI_STUCK_JOB_S', 'GUARD_MAX_VMS', 'GUARD_MAX_TRIPS',
                'GUARD_TRIP_WINDOW_S', 'GUARD_UNREG_S', 'GUARD_WINDOW_S', 'NBCI_POLL_WINDOW_H', 'HEALTH_MAX_S',
                'STALE_EVENT_S', 'REPORT_HOUR_UTC', 'IMAGE_MAX_AGE_D')

    def test_given_controller_then_no_knob_comes_from_env(self):
        for f, s in self.SRC.items():
            for k in self.KNOB_ENV:
                self.assertNotRegex(s, r"(E|environ\.get|getenv)\(\s*'%s'" % k, '%s reads %s from env' % (f, k))

    def test_given_controller_then_no_lifetime_literal_in_a_gce_body(self):
        for f, s in self.SRC.items():
            self.assertNotRegex(s, r"'maxRunDuration': \{'seconds': \d", f)
            self.assertNotRegex(s, r"cfg\.get\('max_run_s'", f)

    def test_given_bootstrap_then_it_writes_no_policy_knob_to_env(self):
        s = open(os.path.join(CTL, 'bootstrap.sh')).read()
        for k in ('NB_DAILY_CAP_USD', 'NB_DAILY_VM_MIN', 'RUNNER_BOOT', 'RECONCILE_S', 'POLL_S', 'NBCI_POLL_WINDOW_H'):
            self.assertNotRegex(s, r'(?m)^%s=' % k, 'bootstrap.sh still writes %s' % k)


class NoForbiddenHosts(unittest.TestCase):
    def test_given_workflows_and_scripts_then_no_forbidden_runner_label(self):
        wf = os.path.join(ROOT, '.github', 'workflows')
        for f in sorted(os.listdir(wf)):
            for i, line in enumerate(open(os.path.join(wf, f)), 1):
                code = line.split('#', 1)[0]
                for bad in POLICY['forbidden_labels']:
                    self.assertNotIn(bad, code, '%s:%d uses %s' % (f, i, bad))

    def test_given_retired_burst_scripts_then_they_stay_deleted(self):
        for f in ('scripts/nb-batch.sh', 'scripts/burst/burst-up.sh', 'scripts/burst/size.sh', '.github/workflows/burst-on-label.yml'):
            self.assertFalse(os.path.exists(os.path.join(ROOT, f)), f)


WF = os.path.join(ROOT, '.github', 'workflows')
# (reusable workflow, job) -> ci/policy.json timeouts_min tier. GitHub needs the number in the YAML; this table is
# the one mapping, and the test below makes every job equal its policy value. 'gate*' = is_shell ? gate_shell : gate.
TIERS = {
    'neonbee-deploy-backend': {'route': 'route', 'gate': 'gate', 'security': 'security', 'contract-tests': 'contract',
                               'integration-tests': 'integration', 'build-deploy': 'build_deploy', 'ship': 'build_deploy', 'notify': 'notify'},
    'neonbee-deploy-nextjs': {'route': 'route', 'gate': 'gate', 'security': 'security', 'build-deploy': 'build_deploy', 'ship': 'build_deploy',
                              'notify': 'notify'},
    'neonbee-deploy-preview': {'route': 'route', 'check': 'preview_check', 'gate-ok': 'preview_gate_ok',
                               'build-deploy': 'build_deploy'},
    'neonbee-deploy-prod': {'route': 'route', 'gate': 'gate*', 'contract-tests': 'contract',
                            'integration-tests': 'integration', 'build-deploy': 'build_deploy', 'ship': 'build_deploy', 'notify': 'notify'},
    'neonbee-deploy-vite-mfe': {'route': 'route', 'gate': 'gate*', 'security': 'security',
                                'build-deploy': 'build_deploy', 'ship': 'build_deploy', 'notify': 'notify'},
    'neonbee-pr-gate': {'route': 'route', 'unit': 'pr_unit', 'security': 'pr_security', 'gate': 'pr_gate_aggregate',
                        'contract-tests': 'contract', 'integration-tests': 'integration'},
    'neonbee-deploy-s3-release': {'release': 's3_release'},
    'neonbee-preview-teardown': {'teardown': 'preview_teardown'},
    'neonbee-sync-secrets-aws': {'sync': 'sync_secrets'},
    'neonbee-rollback': {'rollback': 'rollback', 'notify': 'notify'},
    'deploy': {'route': 'central_route', 'fetch': 'fetch', 'unit': 'pr_unit', 'security': 'security', 'build': 'build_deploy',
               'deploy': 'ship'},
    'gate': {'route': 'route', 'fetch': 'fetch', 'check': 'gate_check',
             'verdict': 'pr_gate_aggregate'},
}
ROUTED = ('neonbee-deploy-backend', 'neonbee-deploy-nextjs', 'neonbee-deploy-preview', 'neonbee-deploy-prod',
          'neonbee-deploy-vite-mfe', 'neonbee-pr-gate')


def _wf(name):
    import yaml
    return yaml.safe_load(open(os.path.join(WF, name + '.yml')))


def _wf_text():
    return {f: open(os.path.join(WF, f)).read() for f in sorted(os.listdir(WF)) if f.endswith('.yml')}


@unittest.skipUnless(__import__('importlib').util.find_spec('yaml'), 'pyyaml not installed')
class WorkflowTimeouts(unittest.TestCase):
    def test_given_every_reusable_workflow_then_each_job_has_a_timeout(self):
        for f in sorted(os.listdir(WF)):
            y = _wf(f[:-4])
            on = y.get(True) or y.get('on') or {}
            if not (isinstance(on, dict) and 'workflow_call' in on) and f[:-4] not in TIERS:
                continue
            self.assertIn(f[:-4], TIERS, '%s: reusable workflow missing from the timeout tier table' % f)
            for job, d in y['jobs'].items():
                self.assertIn('timeout-minutes', d, '%s job %s has no timeout' % (f, job))
                self.assertIn(job, TIERS[f[:-4]], '%s job %s has no policy tier' % (f, job))

    def test_given_every_tiered_job_then_its_timeout_equals_the_policy(self):
        t = POLICY['timeouts_min']
        for f, jobs in TIERS.items():
            y = _wf(f)
            for job, tier in jobs.items():
                got = y['jobs'][job]['timeout-minutes']
                want = ('${{ inputs.is_shell && %d || %d }}' % (t['gate_shell'], t['gate'])) if tier == 'gate*' else t[tier]
                self.assertEqual(got, want, '%s job %s' % (f, job))

    def test_given_workflows_then_no_repo_name_is_hard_coded(self):
        for f, s in _wf_text().items():
            self.assertNotRegex(s, r"github\.repository == 'Neonbee-ai/", f)


class SharedRoute(unittest.TestCase):
    ACTION = os.path.join(ROOT, '.github', 'actions', 'nb-route', 'action.yml')

    def test_given_the_routed_workflows_then_each_uses_the_one_route_action(self):
        for f in ROUTED:
            s = open(os.path.join(WF, f + '.yml')).read()
            self.assertEqual(s.count('uses: Neonbee-ai/neonbee-devops/.github/actions/nb-route@main'), 1, f)
            self.assertNotIn('lane=\'["self-hosted","runner-vm"]\'', s, '%s still carries its own route script' % f)
            self.assertNotIn('lane=\'["self-hosted","nb-ci"]\'', s, '%s still carries its own route script' % f)
            self.assertNotIn('prior_pass=$out', s, '%s still carries its own prior-pass script' % f)

    def test_given_the_route_action_then_it_holds_the_lane_and_both_reuse_scripts_once(self):
        s = open(self.ACTION).read()
        self.assertEqual(s.count('lane=\'["self-hosted","nb-ci"]\'; why="NB_BURST='), 1)      # the one default lane (Phase 6 step 8)
        self.assertNotIn('lane=\'["self-hosted","runner-vm"]\'', s)
        self.assertNotIn('CI_MODE', s)
        self.assertNotIn('lane=\'["self-hosted","nb-auto"]\'', s)
        self.assertEqual(s.count('echo "prior_pass=$out"'), 2)       # reuse=pr and reuse=gate


class WorkflowRetries(unittest.TestCase):
    def test_given_npm_retry_loops_then_attempts_and_backoff_equal_policy(self):
        r = POLICY['retries']
        for f, s in _wf_text().items():
            for m in re.finditer(r'for attempt in ([0-9 ]+);', s):
                self.assertEqual(len(m.group(1).split()), r['npm_ci_attempts'], f)
            for m in re.finditer(r'sleep \$\(\(attempt \* (\d+)\)\)', s):
                self.assertIn(int(m.group(1)), (r['npm_ci_backoff_s'], r['gitleaks_backoff_s']), f)

    def test_given_backend_health_loop_then_it_equals_policy(self):
        r = POLICY['retries']
        s = open(os.path.join(WF, 'neonbee-deploy-backend.yml')).read()
        for m in re.finditer(r'for i in \{1\.\.(\d+)\}', s):
            self.assertEqual(int(m.group(1)), r['health_checks'])


class GivenARepoThatOptsIntoTheGateTypecheck(unittest.TestCase):
    """`npm run typecheck --if-present || npm run type-check --if-present` skipped the check
    for repos defining only `type-check` (the first call exits 0) and let a passing
    `type-check` mask a failing `typecheck` (dailystore-admin-fe, 2026-12-18: 4x TS2322
    reached the prod build). The step's own line runs here against a fake npm."""

    def _run(self, scripts):
        body = open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-pr-gate.yml')).read()
        m = re.search(r"^\s*(if npm run \| grep -qE '\^  typecheck\$'; then .*; fi)$", body, re.M)
        self.assertIsNotNone(m, 'the Typecheck step must pick exactly one script')
        listing = ''.join('  %s\\n    cmd\\n' % n for n in scripts)
        cases = ''.join('  %s) exit %d;;\n' % (n, c) for n, c in scripts.items())
        fake = ('npm() { [ "$1" = run ] || return 2; [ -z "$2" ] && { printf "' + listing + '"; return 0; }\n'
                'case "$2" in\n' + cases + '  *) echo "missing script: $2" >&2; exit 1;;\nesac; }\n')
        return subprocess.run(['bash', '-c', fake + m.group(1)], capture_output=True).returncode

    def test_when_only_type_check_exists_and_fails_then_the_step_fails(self):
        self.assertNotEqual(self._run({'type-check': 2}), 0)

    def test_when_typecheck_fails_and_type_check_passes_then_the_step_fails(self):
        self.assertNotEqual(self._run({'typecheck': 2, 'type-check': 0}), 0)

    def test_when_typecheck_passes_then_the_step_passes(self):
        self.assertEqual(self._run({'typecheck': 0, 'type-check': 2}), 0)

    def test_when_only_type_check_exists_and_passes_then_the_step_passes(self):
        self.assertEqual(self._run({'type-check': 0}), 0)


FE_OPT_IN = "if: inputs.typecheck && inputs.deploy_type != 'backend'"
RESOLVE = 'Resolve real @so360 packages for the typecheck'
RESTORE = 'Restore node_modules/@so360 for the unit tests'


def _unit_steps():
    """Step name -> raw step text, in order, for the gate's `unit` job (no yaml dependency)."""
    body = open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-pr-gate.yml')).read()
    job = body.split('\n  unit:\n', 1)[1].split('\n  security:\n', 1)[0]
    steps = {}
    for chunk in re.split(r'\n(?=      - )', job)[1:]:
        m = re.match(r'      - name: (.+)', chunk)
        if m:
            steps[m.group(1).strip()] = re.split(r'\n      #', chunk)[0]
    return steps


def _run_body(step):
    m = re.search(r'\n        run: \|\n((?:          .*\n?|\s*\n)+)', step + '\n')
    return '\n'.join(ln[10:] for ln in m.group(1).split('\n'))


class GivenAFrontEndThatOptsIntoTheGateTypecheck(unittest.TestCase):
    """dailystore-admin-fe (2026-12-18): the opt-in Typecheck ran against the hand-written
    .ci-stubs and failed on code the prod build (real so360-shell-fe packages) built green.
    The typecheck now sees the real packages; the unit tests keep the stubs; backends and
    repos that do not opt in are untouched."""

    def setUp(self):
        self.steps = _unit_steps()
        self.order = list(self.steps)

    def test_when_the_gate_runs_then_the_real_package_checkout_is_gated_to_the_non_backend_opt_in(self):
        self.assertIn(FE_OPT_IN, self.steps[RESOLVE])

    def test_when_the_gate_runs_then_the_stub_restore_is_gated_to_the_non_backend_opt_in(self):
        self.assertIn(FE_OPT_IN, self.steps[RESTORE])

    def test_when_a_front_end_opts_in_then_the_typecheck_runs_between_the_real_packages_and_the_restore(self):
        idx = [self.order.index(n) for n in ('Inject ci-stubs for MFE repos', RESOLVE, 'Typecheck', RESTORE, 'Run unit tests')]
        self.assertEqual(idx, sorted(idx))
        self.assertEqual(self.order.index('Typecheck'), self.order.index(RESOLVE) + 1)
        self.assertEqual(self.order.index(RESTORE), self.order.index('Typecheck') + 1)

    def test_when_a_backend_runs_then_its_typecheck_and_stub_steps_are_unchanged(self):
        self.assertIn("if: inputs.typecheck || (inputs.deploy_type == 'backend' && !inputs.skip_typecheck)", self.steps['Typecheck'])
        self.assertNotIn('\n        if:', self.steps['Inject ci-stubs for MFE repos'])

    def test_when_the_shell_fe_checkout_fails_then_the_step_fails_loudly(self):
        run = _run_body(self.steps[RESOLVE])
        clone = run.split('git clone', 1)[1].split('\n(', 1)[0]
        self.assertRegex(clone, r'\|\| \{ echo "::error::[^"]+"; exit 1; \}')
        self.assertNotIn('|| true', clone)
        self.assertNotIn('.ci-stubs/', run, 'the typecheck must never fall back to the stubs')

    def test_when_the_real_packages_are_resolved_then_it_is_the_prod_build_mechanism(self):
        run = _run_body(self.steps[RESOLVE])
        prod = open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-deploy-prod.yml')).read()
        for same in ('git clone --depth 1 --filter=blob:none --sparse', 'github.com/Neonbee-ai/so360-shell-fe.git',
                     'git sparse-checkout set packages', 'for p in shell-context design-system event-bus formatters; do',
                     'node scripts/src-hash.cjs --check',
                     'for pkg in shell-context design-system event-bus formatters cross-link theme; do'):
            self.assertIn(same, prod)
            self.assertIn(same, run)

    def test_when_the_real_packages_are_resolved_then_nothing_lands_outside_the_job(self):
        run = _run_body(self.steps[RESOLVE])
        self.assertIn('SHELL_FE="$RUNNER_TEMP/_shell-fe"', run)
        self.assertNotIn('ln -s', run)

    def test_when_the_typecheck_is_done_then_the_unit_tests_get_the_stubs_back(self):
        import tempfile
        mv_aside = next(ln for ln in _run_body(self.steps[RESOLVE]).split('\n') if 'nb-so360-before-typecheck' in ln and ln.startswith('if '))
        with tempfile.TemporaryDirectory() as ws:
            os.makedirs(os.path.join(ws, 'node_modules', '@so360', 'design-system'))
            open(os.path.join(ws, 'node_modules', '@so360', 'design-system', 'stub'), 'w').close()
            script = (mv_aside + '\nmkdir -p node_modules/@so360/design-system && touch node_modules/@so360/design-system/real\n'
                      + _run_body(self.steps[RESTORE]))
            r = subprocess.run(['bash', '-e', '-c', script], cwd=ws, capture_output=True, env=dict(os.environ, RUNNER_TEMP=ws))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(os.listdir(os.path.join(ws, 'node_modules', '@so360', 'design-system')), ['stub'])


if __name__ == '__main__':
    unittest.main()

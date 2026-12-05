"""BDD tests for per-service secret values (Pulse b4a3b772): policy services.<repo>[.<branch>].env_secret_map
{ENV_VAR: SOURCE_SECRET} writes ENV_VAR from repo secret SOURCE_SECRET, so two services can hold different values for the
same env var name (VENDOR_BANK_ENC_KEY, GEMINI_API_KEY, OPENAI_API_KEY, AWS_*). No network, no secret values."""
import copy, hashlib, json, os, re, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
sys.path.insert(0, os.path.join(ROOT, 'tests'))
import nbci_deploy as D  # noqa: E402
from test_policy_invariants import _validate  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SCHEMA = json.load(open(os.path.join(ROOT, 'ci', 'policy.schema.json')))
WF_PATH = os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')
SHA = 'a' * 40
BE = 'so360-maintenance-be'          # a central_pilot backend, used as the test vehicle
CONTROL = sorted(D.NEVER_IN_SERVICE_ENV)
# what the policy must express today (develop only: the values were compared on the Dev VM)
EXPECTED_DEVELOP_MAPS = {
    'so360-neura-be': {'GEMINI_API_KEY': 'NEURA_GEMINI_API_KEY', 'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'},
    'so360-accounting-be': {'VENDOR_BANK_ENC_KEY': 'ACCOUNTING_BANK_ENC_KEY'},
    'so360-connect-be': {'AWS_ACCESS_KEY_ID': 'CONNECT_AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY': 'CONNECT_AWS_SECRET_ACCESS_KEY'},
}


def policy_with(top=None, develop=None):
    p = copy.deepcopy(POLICY)
    s = p['deploy']['services'][BE]
    s.update(top or {})
    if develop:
        s.setdefault('develop', {}).update(develop)
    return p


def render(p, secrets, branch='develop'):
    text, keys, missing = D.render_env(D.resolve(BE, branch, p), secrets, SHA)
    return dict(l.split('=', 1) for l in text.splitlines()), missing


def env_step():
    import yaml
    steps = yaml.safe_load(open(WF_PATH).read())['jobs']['deploy']['steps']
    st = next(s for s in steps if s.get('name', '').startswith('Write the service .env'))
    out = set()
    for k, v in (st.get('env') or {}).items():
        if 'secrets' in str(v):
            n = k[len(D.SECRET_ENV_PREFIX):]
            assert k.startswith(D.SECRET_ENV_PREFIX) and v == '${{ secrets.%s }}' % n, (k, v)
            out.add(n)
    return out


BASE = {n: 'base-' + n for n in D.needed_secrets(POLICY, 'env')}


class MappingApplied(unittest.TestCase):
    def test_given_a_mapped_env_var_when_the_env_is_rendered_then_its_value_comes_from_the_mapped_secret(self):
        p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'}})
        env, missing = render(p, dict(BASE, OPENAI_API_KEY='shared', NEURA_OPENAI_API_KEY='own'))
        self.assertEqual((env['OPENAI_API_KEY'], missing), ('own', []))

    def test_given_a_mapped_env_var_that_has_a_dev_alias_when_rendered_on_develop_then_the_mapped_secret_beats_the_alias(self):
        p = policy_with({'extra_env_secrets': ['AWS_ACCESS_KEY_ID']}, {'env_secret_map': {'AWS_ACCESS_KEY_ID': 'CONNECT_AWS_ACCESS_KEY_ID'}})
        env, _ = render(p, dict(BASE, AWS_ACCESS_KEY_ID='shared', AWS_ACCESS_KEY_ID_DEV='shared-dev', CONNECT_AWS_ACCESS_KEY_ID='own'))
        self.assertEqual(env['AWS_ACCESS_KEY_ID'], 'own')

    def test_given_a_develop_only_map_when_rendered_on_main_then_the_shared_name_is_used(self):
        p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'}})
        env, _ = render(p, dict(BASE, OPENAI_API_KEY='shared', NEURA_OPENAI_API_KEY='own'), 'main')
        self.assertEqual(env['OPENAI_API_KEY'], 'shared')

    def test_given_the_policy_then_neura_accounting_and_connect_map_their_own_secrets_on_develop(self):
        for repo, want in EXPECTED_DEVELOP_MAPS.items():
            svc = POLICY['deploy']['services'][repo]
            self.assertEqual(svc.get('develop', {}).get('env_secret_map'), want, repo)
            self.assertTrue(set(want) <= set(svc['extra_env_secrets']), repo)       # never a new env var

    def test_given_the_policy_then_no_other_service_or_branch_carries_a_map(self):
        for repo, svc in POLICY['deploy']['services'].items():
            self.assertNotIn('env_secret_map', svc, repo)
            for b in ('qa', 'main'):
                self.assertNotIn('env_secret_map', svc.get(b, {}), repo)
            if repo not in EXPECTED_DEVELOP_MAPS:
                self.assertNotIn('env_secret_map', svc.get('develop', {}), repo)


D_MAIN_ADDED = ('ha_host_secret', 'release_bucket_var', 'ha_probe')


class PilotsUnchanged(unittest.TestCase):
    def test_given_the_ten_pilots_when_cfg_and_env_are_planned_then_both_are_byte_identical_to_the_pre_change_baseline(self):
        base = json.load(open(os.path.join(ROOT, 'tests', 'fixtures', 'central_pilot_env_plan_sha256.json')))
        fake = {n: 'v-' + n for n in D.needed_secrets(POLICY, 'env')}
        h = lambda x: hashlib.sha256(x.encode()).hexdigest()
        got = {}
        ten = sorted({k.split('@')[0] for k in base})   # the 10 live pilots recorded in the baseline; later dry-run pilots have no baseline
        for r in ten:
            for b in ('develop', 'main'):     # qa: manual dry-run only; its plan is covered by tests/test_central_qa_prod.py
                cfg = D.resolve(r, b, POLICY)
                env = h(D.render_env(cfg, fake, SHA)[0]) if cfg['kind'] == 'backend' else None
                for k in D_MAIN_ADDED if b == 'main' else ():
                    cfg.pop(k)              # main-only HA standby / S3 release plan keys added with the qa/main dry-run path
                got['%s@%s' % (r, b)] = {'cfg': h(json.dumps(cfg, sort_keys=True)), 'env': env}
        self.assertEqual(len(ten), 10)
        self.assertTrue(set(ten) <= set(POLICY['deploy']['central_pilot']))
        self.assertEqual(got, base)


class LiveIntent(unittest.TestCase):
    def test_given_the_ten_pilots_when_resolved_then_only_the_ten_live_repos_on_develop_are_live(self):
        # given the ten pilots; when resolved on each central branch; then only these 10 on develop are live (main stays dry-run)
        live = {(r, 'develop') for r in ('so360-help-fe', 'so360-maintenance-be', 'so360-sign-be', 'so360-insight-be',
                                         'so360-platform-help-be', 'so360-platform-help-fe', 'so360-insight-fe',
                                         'so360-signal-fe', 'so360-timesheet-fe', 'so360-mobility-be')}
        got = {(r, b) for r in POLICY['deploy']['central_pilot'] for b in POLICY['deploy']['central_branches']
               if D.resolve(r, b, POLICY)['mode'] != 'dry-run'}
        self.assertEqual(got, live)
        for r, b in live:
            self.assertEqual(D.resolve(r, b, POLICY)['mode'], 'live')


class Refusals(unittest.TestCase):
    def test_given_a_control_plane_source_secret_when_resolved_then_it_is_refused(self):
        for n in CONTROL:
            p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': n}})
            with self.assertRaises(SystemExit, msg=n):
                D.resolve(BE, 'develop', p)

    def test_given_a_bad_source_name_when_the_policy_is_validated_then_the_schema_rejects_it(self):
        for bad in ('neura_openai', 'A-B', '1ABC', 'A B', ''):
            p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': bad}})
            self.assertTrue(_validate(p, SCHEMA), bad)
            with self.assertRaises(SystemExit, msg=bad):
                D.resolve(BE, 'develop', p)

    def test_given_a_bad_env_var_key_when_the_policy_is_validated_then_the_schema_rejects_it(self):
        p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'openai key': 'NEURA_OPENAI_API_KEY'}})
        self.assertTrue(_validate(p, SCHEMA))

    def test_given_a_valid_map_when_the_policy_is_validated_then_the_schema_accepts_it(self):
        p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'}})
        self.assertEqual(_validate(p, SCHEMA), [])

    def test_given_a_map_key_the_service_does_not_already_receive_when_resolved_then_it_is_refused(self):
        p = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'GEMINI_API_KEY': 'NEURA_GEMINI_API_KEY'}})
        with self.assertRaises(SystemExit):
            D.resolve(BE, 'develop', p)


class MissingMappedSecret(unittest.TestCase):
    P = None

    def setUp(self):
        self.P = policy_with({'extra_env_secrets': ['OPENAI_API_KEY']}, {'env_secret_map': {'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'}})

    def test_given_the_mapped_secret_is_missing_when_rendered_then_it_fails_naming_the_secret_and_never_falls_back(self):
        with self.assertRaises(SystemExit) as cm:
            sec = {k: v for k, v in BASE.items() if k != 'NEURA_OPENAI_API_KEY'}
            render(self.P, dict(sec, OPENAI_API_KEY='shared'))
        self.assertIn('NEURA_OPENAI_API_KEY', str(cm.exception))

    def test_given_the_mapped_secret_is_missing_when_the_cli_renders_in_dry_run_then_the_step_fails_and_writes_no_value(self):
        with tempfile.TemporaryDirectory() as t:
            out = os.path.join(t, 'env.ci')
            env = dict(os.environ, CFG=json.dumps(D.resolve(BE, 'develop', self.P)), IN_SHA=SHA, NBS_OPENAI_API_KEY='shared',
                       NBS_SUPABASE_URL='u')
            r = subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'env-render', out],
                               env=env, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('NEURA_OPENAI_API_KEY', r.stderr)
            self.assertFalse(os.path.exists(out) and 'OPENAI_API_KEY=' in open(out).read())


class WorkflowAllowList(unittest.TestCase):
    def test_given_the_policy_maps_then_needed_secrets_include_every_mapped_source(self):
        srcs = {s for m in EXPECTED_DEVELOP_MAPS.values() for s in m.values()}
        self.assertTrue(srcs <= D.needed_secrets(POLICY, 'env'))

    def test_given_the_env_step_then_its_named_nbs_list_equals_needed_secrets_including_mapped_sources(self):
        self.assertEqual(env_step(), D.needed_secrets(POLICY, 'env'))

    def test_given_the_env_step_then_no_control_plane_secret_is_mapped(self):
        self.assertFalse(env_step() & set(CONTROL))

    def test_given_deploy_yml_then_the_secrets_context_is_never_passed_whole_or_looked_up_dynamically(self):
        txt = open(WF_PATH).read()
        self.assertIsNone(re.search(r'(?i)tojson\(\s*secrets\s*\)', txt))
        self.assertNotIn('secrets[', txt)


if __name__ == '__main__':
    unittest.main()

"""runs-on guard (plan item 2.3, ci/runs_on_guard.py).

Given a module repo's workflows, when the PR gate's Security job runs the guard, then a job asking for a bare
self-hosted runner, a GitHub-hosted image or a label no runner carries is flagged (warning in warn mode, error + exit 1
in enforce mode), while expressions, reusable-workflow calls and served labels pass."""
import io, json, os, shutil, sys, tempfile, unittest
from contextlib import redirect_stdout

import yaml

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
sys.path.insert(0, os.path.join(ROOT, 'ci'))
import runs_on_guard as G  # noqa: E402

ALLOW = G.allowed_labels(json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json'))))
POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))


def wf(job_body, top='on: push\n'):
    return top + 'jobs:\n  build:\n' + job_body


def rules(text):
    return [r for _, labels in G.runs_on_entries(text) for r, _ in G.check_labels(labels, ALLOW)]


class Rules(unittest.TestCase):
    def test_given_bare_self_hosted_scalar_when_scanned_then_it_is_flagged(self):
        self.assertEqual(rules(wf('    runs-on: self-hosted\n')), ['bare-self-hosted'])

    def test_given_self_hosted_with_only_os_arch_labels_when_scanned_then_it_is_still_bare(self):
        self.assertEqual(rules(wf('    runs-on: [self-hosted, Linux, X64]\n')), ['bare-self-hosted'])

    def test_given_github_hosted_images_when_scanned_then_each_is_flagged(self):
        for img in ('ubuntu-latest', 'ubuntu-22.04', 'macos-14', 'windows-latest'):
            with self.subTest(img=img):
                self.assertEqual(rules(wf('    runs-on: %s\n' % img)), ['github-hosted'])

    def test_given_a_label_no_runner_carries_when_scanned_then_it_is_flagged(self):
        self.assertEqual(rules(wf('    runs-on: [self-hosted, gpu-xl]\n')), ['unknown-label'])

    def test_given_a_block_list_with_an_unknown_label_when_scanned_then_it_is_flagged(self):
        self.assertEqual(rules(wf('    runs-on:\n      - self-hosted\n      - nb-autoo\n    steps: []\n')), ['unknown-label'])

    def test_given_a_group_mapping_with_bare_labels_when_scanned_then_it_is_flagged(self):
        self.assertEqual(rules(wf('    runs-on:\n      group: Default\n      labels: [self-hosted]\n')), ['bare-self-hosted'])
        self.assertEqual(rules(wf('    runs-on: { group: Default, labels: ubuntu-latest }\n')), ['github-hosted'])


class Passes(unittest.TestCase):
    def test_given_served_labels_when_scanned_then_nothing_is_flagged(self):
        for v in ('[self-hosted, nb-auto]', '[self-hosted, nb-ctl]', '[self-hosted, runner-vm]', '[self-hosted, nb-ci]',
                  '[self-hosted, nb-auto, nb-size-s]', '"nb-deploy-v2"', '[self-hosted, contabo, browsers]'):
            with self.subTest(v=v):
                self.assertEqual(rules(wf('    runs-on: %s\n' % v)), [])

    def test_given_an_expression_when_scanned_then_it_passes(self):
        for v in ("${{ fromJSON(needs.route.outputs.runs_on) }}",
                  "${{ vars.NB_CI_MODE == 'auto' && fromJSON('[\"self-hosted\",\"nb-ctl\"]') || 'x' }}",
                  "[self-hosted, '${{ inputs.lane }}']"):
            with self.subTest(v=v):
                self.assertEqual(rules(wf('    runs-on: %s\n' % v)), [])
        self.assertEqual(rules(wf('    runs-on:\n      - self-hosted\n      - ${{ inputs.lane }}\n')), [])

    def test_given_a_reusable_workflow_call_when_scanned_then_it_passes(self):
        self.assertEqual(rules(wf('    uses: Neonbee-ai/neonbee-devops/.github/workflows/neonbee-pr-gate.yml@main\n'
                                  '    with:\n      runs-on: ubuntu-latest\n')), [])

    def test_given_runs_on_text_in_a_step_or_comment_when_scanned_then_it_is_ignored(self):
        body = ('    runs-on: [self-hosted, nb-auto]  # was ubuntu-latest\n    steps:\n      - run: |\n'
                '          echo "runs-on: ubuntu-latest"\n')
        self.assertEqual(rules(wf(body)), [])

    def test_given_runs_on_outside_jobs_when_scanned_then_it_is_ignored(self):
        self.assertEqual(G.runs_on_entries('env:\n  runs-on: ubuntu-latest\non: push\n'), [])

    def test_given_the_controller_and_contabo_labels_when_the_allow_list_is_derived_then_all_are_served(self):
        for x in ('nb-ctl', 'nb-auto', 'nb-ci', 'nb-deploy-v2', 'nb-size-s', 'runner-vm', 'nb-route', 'nb-pool', 'contabo', 'browsers'):
            self.assertIn(x, ALLOW)

    def test_given_the_removed_legacy_labels_when_the_allow_list_is_derived_then_none_is_served(self):
        for x in ('nb-deploy', 'lane-dev', 'lane-prod', 'lane-burst'):
            self.assertNotIn(x, ALLOW)

    def test_given_a_workflow_asking_for_a_removed_label_when_scanned_then_it_is_flagged(self):
        for v in ('[self-hosted, nb-deploy]', '[self-hosted, runner-vm, lane-prod]', '[self-hosted, lane-burst]', '[self-hosted, lane-dev]'):
            with self.subTest(v=v):
                self.assertEqual(rules(wf('    runs-on: %s\n' % v)), ['unknown-label'])

    def test_given_the_contabo_provision_script_then_every_label_it_registers_is_allowed(self):
        line = [l for l in open(os.path.join(ROOT, 'runner', 'contabo', 'provision.sh')) if l.startswith('LABELS=')][0]
        labels = line.strip().split('=', 1)[1].split(',')
        self.assertIn('nb-size-s', labels)
        self.assertEqual([x for x in labels if x.lower() not in ALLOW], [])


class Modes(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        d = os.path.join(self.root, '.github', 'workflows')
        os.makedirs(d)
        open(os.path.join(d, 'deploy.yml'), 'w').write(wf('    runs-on: self-hosted\n'))
        open(os.path.join(d, 'deploy.yml.standalone-bak'), 'w').write(wf('    runs-on: ubuntu-latest\n'))
        open(os.path.join(d, 'ok.yaml'), 'w').write(wf('    runs-on: [self-hosted, nb-auto]\n'))

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_guard(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = G.main(['--root', self.root] + list(args))
        return rc, out.getvalue()

    def test_given_warn_mode_when_a_violation_exists_then_it_warns_and_exits_0(self):
        rc, out = self.run_guard('--mode', 'warn')
        self.assertEqual(rc, 0)
        self.assertIn('::warning file=.github/workflows/deploy.yml,line=4,', out)
        self.assertIn('1 violation(s)', out)

    def test_given_enforce_mode_when_a_violation_exists_then_it_errors_and_exits_1(self):
        rc, out = self.run_guard('--mode', 'enforce')
        self.assertEqual(rc, 1)
        self.assertIn('::error file=.github/workflows/deploy.yml', out)

    def test_given_a_standalone_bak_file_when_scanned_then_it_is_skipped(self):
        _, out = self.run_guard('--mode', 'warn')
        self.assertNotIn('standalone-bak', out)

    def test_given_off_mode_when_run_then_nothing_is_scanned(self):
        rc, out = self.run_guard('--mode', 'off')
        self.assertEqual((rc, '::' in out), (0, False))

    def test_given_no_mode_flag_when_run_then_the_policy_mode_is_used(self):
        rc, out = self.run_guard()
        self.assertIn('mode %s' % POLICY['runs_on_guard']['mode'], out)

    def test_given_enforce_mode_when_the_repo_is_clean_then_it_exits_0(self):
        os.remove(os.path.join(self.root, '.github', 'workflows', 'deploy.yml'))
        self.assertEqual(self.run_guard('--mode', 'enforce')[0], 0)


class Wiring(unittest.TestCase):
    def test_given_the_rollout_then_the_policy_default_is_warn(self):
        self.assertEqual(POLICY['runs_on_guard']['mode'], 'warn')
        self.assertEqual(G.policy_mode({}), 'warn')
        self.assertEqual(G.policy_mode({'runs_on_guard': {'mode': 'bogus'}}), 'warn')

    def test_given_the_pr_gate_then_security_runs_the_guard_after_the_checkout(self):
        steps = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-pr-gate.yml')))['jobs']['security']['steps']
        uses = [s.get('uses', '') for s in steps]
        i = uses.index('Neonbee-ai/neonbee-devops/.github/actions/nb-runs-on-guard@main')
        self.assertTrue(uses[i - 1].startswith('actions/checkout@'))
        self.assertEqual(sum(u.startswith('actions/checkout@') for u in uses), 1)

    def test_given_the_action_then_it_runs_this_repos_script_without_a_mode_override(self):
        a = yaml.safe_load(open(os.path.join(ROOT, '.github', 'actions', 'nb-runs-on-guard', 'action.yml')))
        run = a['runs']['steps'][0]['run']
        self.assertIn('$GITHUB_ACTION_PATH/../../../ci/runs_on_guard.py', run)
        self.assertNotIn('--mode', run)
        self.assertTrue(os.path.exists(os.path.join(ROOT, '.github', 'actions', 'nb-runs-on-guard', '../../../ci/runs_on_guard.py')))


if __name__ == '__main__':
    unittest.main()

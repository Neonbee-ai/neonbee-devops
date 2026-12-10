"""ci/policy_lint.py: no lifecycle/time/cost knob outside ci/policy.json, no forbidden runner label.

Given a file with a hard-coded knob or a forbidden runs-on, when it is linted, then it is reported; given the same file
free of them (or the one allowed timeout-minutes literal), then it is clean; given this repo, then it is clean."""
import os, sys, tempfile, unittest

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
sys.path.insert(0, os.path.join(ROOT, 'ci'))
import policy_lint as PL  # noqa: E402

WF = '.github/workflows/x.yml'


def rules(path, text):
    return [r for _, r, _ in PL.lint_text(path, text)]


class RunnerLabels(unittest.TestCase):
    def test_given_forbidden_runs_on_then_each_is_reported(self):
        for bad in ('ubuntu-latest', 'macmini', 'mini', 'contabo', '[self-hosted, macOS]', '[self-hosted, contabo]',
                    '[self-hosted, Linux]', 'self-hosted', '[ubuntu-latest]'):
            self.assertEqual(rules(WF, 'jobs:\n  a:\n    runs-on: %s\n' % bad), ['runner-label'], bad)

    def test_given_a_block_list_runs_on_then_it_is_checked_too(self):
        self.assertEqual(rules(WF, 'a:\n  runs-on:\n    - self-hosted\n    - ubuntu-latest\n'), ['runner-label'])
        self.assertEqual(rules(WF, 'a:\n  runs-on:\n    - self-hosted\n    - Linux\n'), ['runner-label'])

    def test_given_nbci_labels_then_clean(self):
        for ok in ('[self-hosted, runner-vm]', '[self-hosted, nb-route]', "${{ fromJSON(needs.route.outputs.runs_on) }}",
                   "${{ vars.NB_CI_MODE == 'auto' && fromJSON('[\"self-hosted\",\"nb-ctl\"]') || fromJSON('[\"self-hosted\",\"nb-route\"]') }}"):
            self.assertEqual(rules(WF, 'a:\n  runs-on: %s\n' % ok), [], ok)

    def test_given_gate_hosts_default_with_a_mac_mini_then_reported(self):
        self.assertEqual(rules('scripts/x.sh', 'H=${GATE_HOSTS:-macmini}\n'), ['gate-host'])
        self.assertEqual(rules('scripts/x.sh', 'GATE_HOSTS=${GATE_HOSTS:-macmini}\n'), ['gate-host'])
        self.assertEqual(rules('.github/workflows/x.yml', '    env:\n      GATE_HOSTS: macmini,gb1\n'), ['gate-host'])
        self.assertEqual(rules('scripts/x.sh', 'GATE_HOSTS=${GATE_HOSTS:-}\n'), [])


class KnobLiterals(unittest.TestCase):
    def test_given_a_hard_coded_knob_then_it_is_reported(self):
        for path, line in (('scripts/a.sh', 'IDLE_MIN=${NB_IDLE_MIN:-3}'),
                           ('scripts/a.sh', 'MAX_RUN=${BURST_MAX_RUN_S:-10800}'),
                           ('runner/a.py', "IDLE_S = E('IDLE_S', '180')"),
                           ('runner/a.py', 'IDLE_S = 180'),
                           ('runner/a.py', 'def f(x, max_age_s=86400):'),
                           ('runner/a.py', 'def f(x, timeout=30):'),
                           ('runner/a.py', "MAX_RETRIES = int(os.environ.get('MAX_RETRIES', 5))"),
                           ('.github/workflows/x.yml', "      NPM_RETRY_TIMEOUT: '30000'"),
                           ('.github/workflows/x.yml', '    retry_backoff: 15'),
                           ('runner/a.js', 'const lifetime = 3600')):
            self.assertEqual(rules(path, line + '\n'), ['knob-literal'], line)

    def test_given_a_value_read_from_policy_then_clean(self):
        for path, line in (('runner/a.py', "IDLE_S = P.get('vm.idle_delete_s')"),
                           ('scripts/a.sh', 'IDLE_MIN=$(policy vm.idle_delete_s)'),
                           ('scripts/a.sh', 'IDLE_MIN=${NB_IDLE_MIN:?set from policy}'),
                           ('runner/a.py', 'def f(x, max_age_s=MAX_AGE_S):'),
                           ('runner/a.py', "r = urlopen(req, timeout=20)"),
                           ('runner/a.py', "notify(st, t, key='k', window_s=3600)")):
            self.assertEqual(rules(path, line + '\n'), [], line)

    def test_given_timeout_minutes_in_a_workflow_then_it_is_the_only_allowed_literal(self):
        self.assertEqual(rules(WF, 'a:\n  timeout-minutes: 20\n'), [])
        self.assertEqual(rules(WF, 'a:\n  timeout-minutes: ${{ inputs.is_shell && 40 || 20 }}\n'), [])
        self.assertEqual(rules('scripts/a.sh', 'timeout-minutes: 20\n'), ['knob-literal'])   # allowed in workflows only
        self.assertEqual(rules(WF, 'a:\n  idle-timeout: 20\n'), ['knob-literal'])

    def test_given_a_comment_then_it_is_ignored(self):
        self.assertEqual(rules('runner/a.py', '# IDLE_S = 180\n'), [])
        self.assertEqual(rules('scripts/a.sh', '  # idle=${X:-180}\n'), [])


class RatchetBaseline(unittest.TestCase):
    def _repo(self, files, baseline=None):
        d = tempfile.mkdtemp()
        for p, t in files.items():
            os.makedirs(os.path.dirname(os.path.join(d, p)), exist_ok=True)
            open(os.path.join(d, p), 'w').write(t)
        if baseline is not None:
            os.makedirs(os.path.join(d, 'ci'), exist_ok=True)
            open(os.path.join(d, PL.BASELINE), 'w').write(baseline)
        return d

    def test_given_a_new_violation_then_it_is_new(self):
        d = self._repo({'scripts/a.sh': 'IDLE_MIN=${X_IDLE:-3}\n'}, '# none\n')
        self.assertEqual(PL.check(d), (['scripts/a.sh:knob-literal: IDLE_MIN=${X_IDLE:-3}'], []))

    def test_given_a_baselined_violation_then_clean_whatever_its_line_number(self):
        d = self._repo({'scripts/a.sh': '\n\nIDLE_MIN=${X_IDLE:-3}\n'}, 'scripts/a.sh:knob-literal: IDLE_MIN=${X_IDLE:-3}\n')
        self.assertEqual(PL.check(d), ([], []))

    def test_given_a_baseline_entry_that_was_fixed_then_it_is_stale_and_fails(self):
        d = self._repo({'scripts/a.sh': 'echo ok\n'}, 'scripts/a.sh:knob-literal: IDLE_MIN=${X_IDLE:-3}\n')
        self.assertEqual(PL.check(d), ([], ['scripts/a.sh:knob-literal: IDLE_MIN=${X_IDLE:-3}']))


class ThisRepo(unittest.TestCase):
    def test_given_this_repo_then_lint_is_clean(self):
        self.assertEqual(PL.check(ROOT), ([], []))

    def test_given_a_forbidden_label_anywhere_in_the_repo_workflows_then_none(self):
        bad = [v for v in PL.lint_repo(ROOT) if ': runner-label:' in v or ': gate-host:' in v]
        self.assertEqual(bad, [])

    def test_given_the_baseline_then_it_holds_no_runner_label_or_gate_host(self):
        txt = open(os.path.join(ROOT, PL.BASELINE)).read()
        self.assertNotIn('runner-label', txt)
        self.assertNotIn('gate-host', txt)


if __name__ == '__main__':
    unittest.main()

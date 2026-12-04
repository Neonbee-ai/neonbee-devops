"""scripts/phase7-remove-repo-deploy.py: drop only the develop deploy path from a module repo's deploy.yml.

Given a deploy.yml of the standard shape, when the codemod runs, then develop leaves the push trigger and the deploy job
is guarded against develop, while qa, previews and comments stay; given the result, then a second run changes nothing;
given a shape it does not understand, then it refuses with exit 2 and leaves the file alone."""
import importlib.util, io, os, subprocess, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout

import yaml

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
SCRIPT = os.path.join(ROOT, 'scripts', 'phase7-remove-repo-deploy.py')
spec = importlib.util.spec_from_file_location('phase7', SCRIPT)
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)

STD = """name: Deploy X   # keep this comment

on:
  push:
    branches: [develop, qa, 'feat/**', 'fix/**']
  workflow_dispatch:
  delete:

jobs:
  deploy:
    if: github.event_name != 'delete' && !startsWith(github.ref, 'refs/heads/feat/')
    uses: Neonbee-ai/neonbee-devops/.github/workflows/neonbee-deploy-backend.yml@main
    with:
      service_name: x   # inline comment
    secrets: inherit

  preview:
    if: startsWith(github.ref, 'refs/heads/feat/')
    uses: Neonbee-ai/neonbee-devops/.github/workflows/neonbee-deploy-preview.yml@main

  preview-teardown:
    if: github.event_name == 'delete'
    uses: Neonbee-ai/neonbee-devops/.github/workflows/neonbee-preview-teardown.yml@main
"""


def doc(text):
    d = yaml.safe_load(text)
    return d, d.get('on', d.get(True))


def run_cli(text, *flags):
    with tempfile.TemporaryDirectory() as t:
        p = os.path.join(t, 'deploy.yml')
        open(p, 'w').write(text)
        r = subprocess.run([sys.executable, SCRIPT, *flags, p], capture_output=True, text=True)
        return r.returncode, r.stdout, r.stderr, open(p).read()


class Apply(unittest.TestCase):
    def test_given_standard_file_then_develop_leaves_trigger_and_deploy_is_guarded(self):
        d, on = doc(P.transform(STD))
        self.assertEqual(on['push']['branches'], ['qa', 'feat/**', 'fix/**'])
        self.assertIn("github.ref != 'refs/heads/develop'", d['jobs']['deploy']['if'])
        self.assertTrue(d['jobs']['deploy']['if'].startswith("github.event_name != 'delete'"))

    def test_given_standard_file_then_previews_qa_comments_and_other_triggers_stay(self):
        out = P.transform(STD)
        d, on = doc(out)
        self.assertEqual(list(d['jobs']), ['deploy', 'preview', 'preview-teardown'])
        self.assertIn('workflow_dispatch', on)
        self.assertIn('qa', on['push']['branches'])
        self.assertIn('# keep this comment', out)
        self.assertIn('# inline comment', out)
        self.assertEqual(d['jobs']['preview']['if'], "startsWith(github.ref, 'refs/heads/feat/')")

    def test_given_standard_file_then_only_two_lines_differ(self):
        a, b = STD.split('\n'), P.transform(STD).split('\n')
        self.assertEqual(len(a), len(b))
        self.assertEqual(sum(x != y for x, y in zip(a, b)), 2)

    def test_given_block_list_branches_then_develop_line_is_removed(self):
        t = STD.replace("[develop, qa, 'feat/**', 'fix/**']", "\n      - develop\n      - qa\n      - 'feat/**'")
        _, on = doc(P.transform(t))
        self.assertEqual(on['push']['branches'], ['qa', 'feat/**'])

    def test_given_or_in_if_then_it_is_parenthesised(self):
        t = STD.replace("github.event_name != 'delete' && !startsWith(github.ref, 'refs/heads/feat/')", "a || b")
        d, _ = doc(P.transform(t))
        self.assertEqual(d['jobs']['deploy']['if'], "(a || b) && github.ref != 'refs/heads/develop'")

    def test_given_no_if_then_a_guard_is_added(self):
        t = STD.replace("    if: github.event_name != 'delete' && !startsWith(github.ref, 'refs/heads/feat/')\n", '')
        d, _ = doc(P.transform(t))
        self.assertEqual(d['jobs']['deploy']['if'], "github.ref != 'refs/heads/develop'")


class Idempotent(unittest.TestCase):
    def test_given_applied_file_then_second_run_is_identical(self):
        once = P.transform(STD)
        self.assertEqual(P.transform(once), once)

    def test_given_applied_file_then_cli_says_already_applied_exit_0(self):
        rc, out, _, _ = run_cli(P.transform(STD))
        self.assertEqual((rc, 'already applied' in out), (0, True))

    def test_given_develop_already_gone_but_no_guard_then_guard_is_added(self):
        t = STD.replace('develop, ', '')
        d, _ = doc(P.transform(t))
        self.assertIn("refs/heads/develop'", d['jobs']['deploy']['if'])


class Cli(unittest.TestCase):
    def test_given_dry_run_then_diff_is_printed_and_file_untouched(self):
        rc, out, _, after = run_cli(STD, '--dry-run')
        self.assertEqual(rc, 0)
        self.assertEqual(after, STD)
        self.assertIn('-    branches: [develop, qa', out)
        self.assertIn("+    branches: [qa, 'feat/**', 'fix/**']", out)

    def test_given_write_run_then_file_is_rewritten(self):
        rc, out, _, after = run_cli(STD)
        self.assertEqual((rc, after), (0, P.transform(STD)))
        self.assertIn('updated', out)

    def test_given_missing_file_then_exit_2(self):
        r = subprocess.run([sys.executable, SCRIPT, '/nonexistent/deploy.yml'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_given_no_args_then_exit_2(self):
        self.assertEqual(subprocess.run([sys.executable, SCRIPT], capture_output=True).returncode, 2)


class Refusals(unittest.TestCase):
    def refused(self, text, why):
        rc, out, err, after = run_cli(text)
        self.assertEqual(rc, 2, err)
        self.assertIn(why, err)
        self.assertEqual(after, text)
        self.assertEqual(out, '')

    def test_given_invalid_yaml_then_refused(self):
        self.refused('a: [unclosed\n', 'not valid YAML')

    def test_given_no_deploy_job_then_refused(self):
        self.refused(STD.replace('  deploy:\n', '  ship:\n'), 'no job named `deploy`')

    def test_given_extra_trigger_then_refused(self):
        self.refused(STD.replace('  delete:\n', '  delete:\n  schedule:\n    - cron: "0 1 * * *"\n'), 'unsupported trigger')

    def test_given_unknown_extra_job_then_refused(self):
        self.refused(STD + "\n  deploy-aws:\n    uses: Neonbee-ai/neonbee-devops/.github/workflows/neonbee-deploy-s3-release.yml@main\n",
                     'unknown job')

    def test_given_deploy_not_a_central_reusable_then_refused(self):
        self.refused(STD.replace('neonbee-deploy-backend.yml@main', 'custom.yml@main'), 'does not call')

    def test_given_job_needing_deploy_then_refused(self):
        self.refused(STD.replace('  preview:\n', '  preview:\n    needs: deploy\n'), 'depends on `deploy`')

    def test_given_develop_is_only_branch_then_refused(self):
        self.refused(STD.replace("[develop, qa, 'feat/**', 'fix/**']", '[develop]'), 'empty')

    def test_given_quoted_if_then_refused(self):
        self.refused(STD.replace("if: github.event_name != 'delete' && !startsWith(github.ref, 'refs/heads/feat/')",
                                 "if: \"github.event_name != 'delete'\""), 'unsupported')  # `if:` shape

    def test_given_expression_wrapped_if_then_refused(self):
        self.refused(STD.replace("if: github.event_name != 'delete' && !startsWith(github.ref, 'refs/heads/feat/')",
                                 "if: ${{ github.event_name != 'delete' }}"), '`if:` shape')

    def test_given_push_without_branches_then_refused(self):
        self.refused(STD.replace("    branches: [develop, qa, 'feat/**', 'fix/**']\n", "    tags: ['v*']\n"), 'branches')


if __name__ == '__main__':
    unittest.main()

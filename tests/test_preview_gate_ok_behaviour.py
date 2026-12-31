"""
BDD specs: the preview's gate-ok step, run as written with a stub `gh` and no real sleeping.

2026-12-29: so360-command run 52611930626 had no PAT_TOKEN, so the check-runs call was refused. The error was hidden and
its JSON body was read as "gate still running", so the job waited 23 min and blamed the gate.
Run: python3 -m unittest discover tests
"""

import os
import subprocess
import tempfile
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REFUSED = 'echo \'{"message":"Resource not accessible by integration","status":"403"}\'; ' \
          'echo "gh: Resource not accessible by integration (HTTP 403)" >&2; exit 1'


def gate_ok(*answers):
    """Run the step; each gh call plays the next answer (a shell snippet), the last one repeats."""
    with open(os.path.join(ROOT, ".github", "workflows", "neonbee-deploy-preview.yml"), encoding="utf-8") as fh:
        script = yaml.safe_load(fh)["jobs"]["gate-ok"]["steps"][0]["run"]
    with tempfile.TemporaryDirectory() as d:
        for i, answer in enumerate(answers, 1):
            with open(os.path.join(d, "answer%d" % i), "w", encoding="utf-8") as fh:
                fh.write(answer + "\n")
        stubs = {
            "gh": 'n=$(($(cat "$STUB/n" 2>/dev/null || echo 0) + 1)); echo $n > "$STUB/n"\n'
                  '[ $n -gt %d ] && n=%d\n. "$STUB/answer$n"\n' % (len(answers), len(answers)),
            "sleep": "exit 0\n",
        }
        for name, body in stubs.items():
            path = os.path.join(d, name)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env bash\n" + body)
            os.chmod(path, 0o755)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"], STUB=d, REPO="o/r", SHA="abc")
        out = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True, timeout=60)
        with open(os.path.join(d, "n"), encoding="utf-8") as fh:
            return out.returncode, out.stdout, int(fh.read())


class GivenThePreviewWaitsForThePrGate(unittest.TestCase):
    def test_when_the_api_refuses_every_call_then_it_fails_fast_with_the_github_error(self):
        code, out, calls = gate_ok(REFUSED)
        self.assertEqual((code, calls), (1, 4))
        self.assertIn("::error::cannot read the PR Gate of abc: gh: Resource not accessible by integration (HTTP 403)", out)

    def test_when_calls_fail_without_any_output_then_it_never_deploys_as_if_there_were_no_gate(self):
        code, out, _ = gate_ok("exit 1")
        self.assertEqual(code, 1)
        self.assertNotIn("deploying", out)

    def test_when_a_call_fails_once_and_the_gate_then_passes_then_the_preview_goes_on(self):
        self.assertEqual(gate_ok("exit 1", 'echo "completed success"')[0], 0)

    def test_when_the_gate_is_running_and_then_fails_then_the_preview_does_not_deploy(self):
        self.assertEqual(gate_ok('echo "in_progress "', 'echo "completed failure"')[0], 1)

    def test_when_there_is_no_gate_check_after_the_grace_window_then_the_preview_goes_on(self):
        code, _, calls = gate_ok('echo "null "')
        self.assertEqual((code, calls), (0, 8))


if __name__ == "__main__":
    unittest.main()

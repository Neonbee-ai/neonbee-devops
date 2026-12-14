"""
BDD specs: every runner class that can pick up a job calling `gh` has the GitHub CLI.

2026-12-12: PR Gate run 48965505459, job `gate / route`, step "Every commit has a Pulse trailer" failed
`gh: command not found` on nbci-legacy-* (packed GCP `legacy` class: stock ubuntu + runner/image/provision.sh).
Run: python3 -m unittest discover tests
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUARD = re.compile(r'command -v gh >/dev/null 2>&1 \|\| \{ echo "::error::gh \(GitHub CLI\) is not installed on runner \$\{RUNNER_NAME')


def read(*parts):
    with open(os.path.join(ROOT, *parts), "r", encoding="utf-8") as fh:
        return fh.read()


class GivenTheGcpRunnerProvisioning(unittest.TestCase):
    """runner/image/provision.sh bakes the nb-ci-runner image and is the startup script of packed (legacy) VMs."""

    def test_when_a_gcp_runner_is_provisioned_then_gh_is_apt_installed(self):
        self.assertRegex(read("runner", "image", "provision.sh"), re.compile(r"^apt-get install -yq [^\n#]*\bgh\b", re.M))

    def test_when_a_packed_vm_boots_then_it_runs_that_same_provision_script(self):
        self.assertIn("open(os.path.join(HERE, '..', 'image', 'provision.sh')).read() if boot == 'startup' or slots",
                      read("runner", "controller", "nbci.py"))


class GivenTheContaboRunnerProvisioning(unittest.TestCase):
    def test_when_a_contabo_host_is_provisioned_then_gh_is_installed_idempotently(self):
        self.assertIn("command -v gh >/dev/null || apt-get install -yq gh", read("runner", "contabo", "provision.sh"))


class GivenTheControllerVm(unittest.TestCase):
    def test_when_the_controller_boots_then_gh_is_installed_for_nb_ctl_jobs(self):
        self.assertIn("command -v gh >/dev/null 2>&1 || apt-get install -yq gh", read("runner", "controller", "bootstrap.sh"))


class GivenAGateStepThatCallsGh(unittest.TestCase):
    def trailer_step(self):
        body = read(".github", "workflows", "neonbee-pr-gate.yml")
        i = body.index("- name: Every commit has a Pulse trailer")
        return body[i:i + 2000]

    def test_when_gh_is_missing_then_the_pulse_trailer_step_fails_naming_the_runner_before_any_gh_call(self):
        s = self.trailer_step()
        g = GUARD.search(s)
        self.assertIsNotNone(g)
        self.assertLess(g.start(), s.index("gh api --paginate"))

    def test_when_gh_is_present_then_the_trailer_check_itself_still_runs(self):
        self.assertIn("TRAILER_RE = re.compile(", self.trailer_step())

    def test_when_gh_is_missing_then_the_preview_gate_poll_fails_instead_of_waiting_out_its_deadline(self):
        body = read(".github", "workflows", "neonbee-deploy-preview.yml")
        i = body.index("deadline=$((SECONDS + 1380))")
        self.assertIsNotNone(GUARD.search(body[max(0, i - 400):i]))


if __name__ == "__main__":
    unittest.main()

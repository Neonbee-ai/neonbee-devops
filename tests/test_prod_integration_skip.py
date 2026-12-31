"""One named commit may skip the integration tier of a production deploy; nothing else may.

The job conditions are read from the real workflow and evaluated, so a change to either one is caught here.
"""
import re
import unittest
from pathlib import Path

import yaml

PROD = Path(__file__).resolve().parent.parent / ".github/workflows/neonbee-deploy-prod.yml"
JOBS = yaml.safe_load(PROD.read_text())["jobs"]
SHA = "38318669eba474682b024b3d379e904a41831a07"
OTHER = "231bac5ae0000000000000000000000000000000"


def holds(condition, **values):
    """Evaluate the small part of GitHub's expression language these conditions use."""
    expr = " ".join(condition.split()).replace("!cancelled()", "True").replace("&&", " and ").replace("||", " or ")
    names = {
        "inputs.deploy_type": values.get("deploy_type", "backend"),
        "needs.route.outputs.prior_pass": values.get("prior_pass", "false"),
        "steps.route.outputs.prior_pass": values.get("prior_pass", "false"),
        "vars.NB_SKIP_INTEGRATION_SHA": values.get("skip", ""),
        "github.sha": values.get("sha", SHA),
        "needs.gate.result": values.get("gate", "success"),
        "needs.contract-tests.result": values.get("contract", "success"),
        "needs.integration-tests.result": values.get("integration", "success"),
    }
    for name, value in names.items():
        expr = expr.replace(name, repr(value))
    if re.search(r"\b(inputs|needs|steps|vars|github)\.", expr):
        raise AssertionError(f"unknown value in the condition: {expr}")
    return bool(eval(expr, {"__builtins__": {}}))  # noqa: S307 - our own workflow text


def tier_runs(**values):
    return holds(JOBS["integration-tests"]["if"], **values)


def builds(**values):
    return holds(JOBS["build-deploy"]["if"], **values)


class GivenAProductionDeployOfABackend(unittest.TestCase):
    def test_given_the_named_commit_when_it_deploys_then_the_integration_tests_are_skipped(self):
        self.assertFalse(tier_runs(skip=SHA, sha=SHA))
        self.assertTrue(builds(integration="skipped"))

    def test_given_another_commit_when_it_deploys_then_the_integration_tests_run_and_a_failure_blocks(self):
        self.assertIn("NB_SKIP_INTEGRATION_SHA", JOBS["integration-tests"]["if"])
        self.assertTrue(tier_runs(skip=SHA, sha=OTHER))
        self.assertFalse(builds(integration="failure"))

    def test_given_no_variable_when_a_backend_deploys_then_the_integration_tests_run(self):
        self.assertTrue(tier_runs())
        self.assertFalse(tier_runs(deploy_type="vite-mfe"))
        self.assertFalse(tier_runs(prior_pass="true"))

    def test_given_an_empty_variable_when_a_backend_deploys_then_the_integration_tests_run(self):
        self.assertIn("NB_SKIP_INTEGRATION_SHA", JOBS["integration-tests"]["if"])
        self.assertTrue(tier_runs(skip=""))

    def test_given_a_short_sha_or_the_word_true_when_a_backend_deploys_then_the_integration_tests_run(self):
        self.assertIn("NB_SKIP_INTEGRATION_SHA", JOBS["integration-tests"]["if"])
        for value in (SHA[:9], "true", "*"):
            self.assertTrue(tier_runs(skip=value), value)

    def test_given_the_named_commit_when_unit_security_or_contract_fails_then_nothing_is_built(self):
        self.assertFalse(tier_runs(skip=SHA))
        self.assertFalse(builds(integration="skipped", gate="failure"))
        self.assertFalse(builds(integration="skipped", contract="failure"))
        for job in ("gate", "contract-tests"):
            self.assertNotIn("NB_SKIP_INTEGRATION_SHA", str(JOBS[job]), job)

    def test_given_the_named_commit_when_it_is_built_then_the_run_warns_that_the_tier_was_skipped(self):
        steps = [s for s in JOBS["route"]["steps"] if "NB_SKIP_INTEGRATION_SHA" in str(s.get("if", ""))]
        self.assertEqual(len(steps), 1)
        self.assertNotIn("needs", JOBS["route"])  # runs first, so no failed check can hide the warning
        self.assertIn("::warning::Integration tests are SKIPPED", steps[0]["run"])
        self.assertTrue(holds(steps[0]["if"], skip=SHA))

    def test_given_the_tier_was_not_skipped_by_the_variable_when_it_deploys_then_there_is_no_warning(self):
        step = next(s for s in JOBS["route"]["steps"] if "NB_SKIP_INTEGRATION_SHA" in str(s.get("if", "")))
        self.assertFalse(holds(step["if"], skip=SHA, sha=OTHER))
        self.assertFalse(holds(step["if"], skip=""))
        self.assertFalse(holds(step["if"], skip=SHA, prior_pass="true"))
        self.assertFalse(holds(step["if"], skip=SHA, deploy_type="vite-mfe"))

    def test_given_only_the_failed_jobs_are_run_again_when_the_tier_is_skipped_then_the_build_warns_too(self):
        steps = [s for s in JOBS["build-deploy"]["steps"] if "NB_SKIP_INTEGRATION_SHA" in str(s.get("if", ""))]
        self.assertEqual(len(steps), 1)
        self.assertIs(steps[0], JOBS["build-deploy"]["steps"][0])  # before any step that can fail
        self.assertIn("::warning::Integration tests are SKIPPED", steps[0]["run"])
        self.assertTrue(holds(steps[0]["if"], skip=SHA, integration="skipped"))
        self.assertFalse(holds(steps[0]["if"], skip=SHA, integration="success"))
        self.assertFalse(holds(steps[0]["if"], skip=SHA, sha=OTHER, integration="skipped"))
        self.assertFalse(holds(steps[0]["if"], skip="", integration="skipped"))
        self.assertFalse(holds(steps[0]["if"], skip=SHA, prior_pass="true", integration="skipped"))
        self.assertFalse(holds(steps[0]["if"], skip=SHA, deploy_type="vite-mfe", integration="skipped"))


if __name__ == "__main__":
    unittest.main()

"""BDD tests: every central-deploy job that puts sources on disk starts from an empty workspace.
2026-12-10: on the long-lived Contabo runners a backend build compiled the previous job's frontend sources
(so360-accounting-be build saw accounting-fe src/App.tsx; its unit job ran the frontend's vitest specs)."""
import os, unittest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOBS = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))['jobs']
CLEAN = 'find "$GITHUB_WORKSPACE" -mindepth 1 -maxdepth 1 -exec rm -rf {} +'


class CleanWorkspace(unittest.TestCase):
    def test_given_a_job_that_extracts_or_checks_out_sources_then_its_first_step_empties_the_workspace(self):
        for job in ('fetch', 'unit', 'security', 'build', 'deploy'):
            with self.subTest(job=job):
                self.assertEqual(JOBS[job]['steps'][0].get('run'), CLEAN)

    def test_given_any_job_with_a_tar_extract_or_checkout_then_it_is_covered(self):
        for name, job in JOBS.items():
            steps = job.get('steps') or []
            touches = any('tar -xzf' in str(s.get('run', '')) or 'download-artifact' in str(s.get('uses', '')) or 'cache/restore' in str(s.get('uses', '')) for s in steps)
            if touches:
                with self.subTest(job=name):
                    self.assertEqual(steps[0].get('run'), CLEAN)

    def test_given_the_clean_step_then_it_only_removes_inside_the_workspace(self):
        self.assertIn('"$GITHUB_WORKSPACE" -mindepth 1', CLEAN)


if __name__ == '__main__':
    unittest.main()

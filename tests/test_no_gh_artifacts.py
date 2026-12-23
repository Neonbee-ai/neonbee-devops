"""BDD tests: CI/CD never uses GitHub Actions artifact storage.

2026-12-22: the org is on the Free plan (500 MB artifact storage, $0 budget). Once the quota was hit every
actions/upload-artifact failed, so every build -> deploy hand-off broke org-wide (so360-crm-be prod run
51021492500: deploy-aws "Artifact not found"). Hand-offs now go through the Actions cache (a separate free
10 GB per repo) and reports go to the job summary. No network."""
import glob, os, re, unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF = {os.path.basename(p): open(p).read() for p in sorted(glob.glob(os.path.join(ROOT, '.github', 'workflows', '*.yml')))}


def steps(doc):
    for jname, job in (doc.get('jobs') or {}).items():
        for s in job.get('steps') or []:
            yield jname, s


class GivenAnyWorkflow(unittest.TestCase):
    def test_given_any_workflow_then_it_never_uploads_or_downloads_an_artifact(self):
        for name, txt in WF.items():
            with self.subTest(workflow=name):
                self.assertNotRegex(txt, r'uses:\s*actions/(upload|download)-artifact')


if __name__ == '__main__':
    unittest.main()

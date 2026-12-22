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


class GivenACacheHandOff(unittest.TestCase):
    def test_given_a_cache_save_then_a_restore_of_the_same_relative_path_exists_and_both_ends_force_gzip(self):
        for name, txt in WF.items():
            doc = yaml.safe_load(txt)
            saves = [(j, s) for j, s in steps(doc) if str(s.get('uses', '')).startswith('actions/cache/save@')]
            restores = [(j, s) for j, s in steps(doc) if str(s.get('uses', '')).startswith('actions/cache/restore@')]
            for j, s in saves:
                path = s['with']['path']
                with self.subTest(workflow=name, job=j, path=path):
                    # The cache version hashes the literal path: a runner-specific absolute path would never match.
                    self.assertFalse(path.startswith('/') or '${{' in path, path)
                    self.assertTrue(re.match(r'^\$\{\{ steps\.ho_\w+\.outputs\.key \}\}$', s['with']['key']), s['with']['key'])
                    job = doc['jobs'][j]
                    self.assertTrue(any('nb-gzip-only' in str(x.get('run', '')) for x in job['steps']))
                    if name != 'neonbee-deploy-prod.yml' or path != 'nb-release.tgz':
                        # nb-release.tgz is restored by the caller's deploy-aws job (neonbee-deploy-s3-release.yml)
                        self.assertTrue(any(r['with']['path'] == path for _, r in restores), path)
            for j, s in restores:
                with self.subTest(workflow=name, job=j, restore=s['with']['path']):
                    self.assertIs(s['with'].get('fail-on-cache-miss'), True)
                    job = doc['jobs'][j]
                    self.assertTrue(any('nb-gzip-only' in str(x.get('run', '')) for x in job['steps']))

    def test_given_a_run_scoped_restore_then_the_sha256_from_the_producer_is_checked(self):
        for name, txt in WF.items():
            doc = yaml.safe_load(txt)
            for j, s in steps(doc):
                if not str(s.get('uses', '')).startswith('actions/cache/restore@') or 'needs.' not in s['with']['key']:
                    continue
                with self.subTest(workflow=name, job=j):
                    job_txt = yaml.safe_dump(doc['jobs'][j])
                    self.assertIn('sha256sum -c -', job_txt)
                    self.assertRegex(job_txt, r'NB_HO_SHA: \$\{\{ needs\.[\w-]+\.outputs\.\w+_sha \}\}')

    def test_given_the_aws_release_then_it_restores_the_newest_bundle_of_this_run(self):
        txt = WF['neonbee-deploy-s3-release.yml']
        self.assertIn('path: nb-release.tgz', txt)
        self.assertIn('${{ inputs.artifact_name }}-${{ github.run_id }}-\n', txt)
        self.assertIn('nb-release-${{ inputs.service_name }}', WF['neonbee-deploy-prod.yml'])


if __name__ == '__main__':
    unittest.main()

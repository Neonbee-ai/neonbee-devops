"""BDD tests: the AQA VM gets a repo-scoped, read-only, 1h GitHub installation token through VM metadata (no App permission
change, no aqa-GH_TOKEN secret needed). The token is minted per VM, never logged, and never written for DRY runs. No network."""
import json, os, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_aqa as A  # noqa: E402
import nbci_io  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
KEY = POLICY['aqa']['gh_token']['metadata_key']
SECRET = 'ghs_SECRETSECRETSECRET'


class FakeGH(nbci_io.GitHub):
    def __init__(self):
        super().__init__(gcp=None)
        self.inst = '555'
        self.jwt = lambda: 'jwt'


class Mint(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.real = nbci_io.req

        def fake(url, method='GET', body=None, headers=None, **k):
            self.sent.append((url, method, body, headers))
            if getattr(self, 'broken', False):
                raise RuntimeError('HTTP 422 body with %s' % SECRET)
            return 201, {'token': SECRET, 'expires_at': 'x'}, {}
        nbci_io.req = fake

    def tearDown(self):
        nbci_io.req = self.real

    def test_given_a_repo_then_the_token_is_requested_for_that_one_repo_with_policy_permissions(self):
        t = FakeGH().scoped_token('so360-crm-fe', POLICY['aqa']['gh_token']['permissions'])
        url, method, body, h = self.sent[0]
        self.assertEqual((t, method, url), (SECRET, 'POST', 'https://api.github.com/app/installations/555/access_tokens'))
        self.assertEqual(body, {'repositories': ['so360-crm-fe'], 'permissions': {'contents': 'read'}})
        self.assertEqual(h['Authorization'], 'Bearer jwt')

    def test_given_the_policy_then_the_token_is_read_only_contents_and_lives_no_longer_than_the_aqa_vm(self):
        g = POLICY['aqa']['gh_token']
        self.assertEqual(g['permissions'], {'contents': 'read'})
        self.assertEqual(g['ttl_s'], 3600)
        self.assertGreaterEqual(g['ttl_s'], POLICY['vm']['max_run_s']['aqa_vm'])      # GitHub fixes the token life at 1h = the VM hard life

    def test_given_the_api_fails_then_the_error_carries_no_response_text(self):
        self.broken = True
        with self.assertRaises(RuntimeError) as c:
            FakeGH().scoped_token('r', {'contents': 'read'})
        self.assertNotIn(SECRET, str(c.exception))
        self.assertNotIn('422', str(c.exception))


class Meta(unittest.TestCase):
    def meta(self, tok):
        return {i['key']: i['value'] for i in A.metadata('dev', 'a' * 40, 'gs://b', ['t1'], '[]', 'gs://e', 's', 'so360-crm-fe', 2, gh_token=tok)}

    def test_given_a_token_then_it_is_one_metadata_item_under_the_policy_key(self):
        m = self.meta(SECRET)
        self.assertEqual(m[KEY], SECRET)
        self.assertEqual(KEY, 'aqa-gh-token')

    def test_given_no_token_then_the_item_is_absent_so_the_vm_falls_back(self):
        self.assertNotIn(KEY, self.meta(''))


class TokenFor(unittest.TestCase):
    def setUp(self):
        self.logs = []

    def log(self, *a):
        self.logs.append(a)

    def test_given_a_repo_then_the_token_comes_from_a_scoped_request_and_nothing_is_logged(self):
        calls = []

        class G:
            def scoped_token(s, repo, perms): calls.append((repo, perms)); return SECRET
        self.assertEqual(A.gh_token_for(G(), 'so360-crm-fe', self.log), SECRET)
        self.assertEqual(calls, [('so360-crm-fe', {'contents': 'read'})])
        self.assertNotIn(SECRET, json.dumps(self.logs))

    def test_given_no_repo_then_no_token_is_minted(self):
        class G:
            def scoped_token(s, *a): raise AssertionError('must not mint')
        self.assertEqual(A.gh_token_for(G(), '', self.log), '')

    def test_given_minting_fails_then_empty_is_returned_and_the_log_has_no_secret(self):
        class G:
            def scoped_token(s, *a): raise RuntimeError('scoped token request failed: HTTPError')
        self.assertEqual(A.gh_token_for(G(), 'r', self.log), '')
        self.assertNotIn(SECRET, json.dumps(self.logs))
        self.assertEqual(self.logs[0][0], 'aqa gh token not minted')


class Wiring(unittest.TestCase):
    SRC = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()

    def test_given_a_dry_run_then_no_token_is_minted(self):
        self.assertIn("gh_token='' if DRY else A.gh_token_for(gh, repo, log)", self.SRC)

    def test_given_the_aqa_create_path_then_the_metadata_items_are_never_logged(self):
        i = self.SRC.index('A.metadata(')
        block = self.SRC[i:i + 2500]
        for line in block.splitlines():
            if 'log(' in line:
                self.assertNotIn('items', line)
                self.assertNotIn('gh_token', line)

    def test_given_the_token_function_then_it_never_logs_the_token(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci_aqa.py')).read()
        fn = s[s.index('def gh_token_for'):]
        fn = fn[:fn.index('\ndef ', 5)] if '\ndef ' in fn[5:] else fn
        for line in fn.splitlines():
            if 'log(' in line:
                self.assertNotIn('tok', line.replace('token not minted', ''))


if __name__ == '__main__':
    unittest.main()

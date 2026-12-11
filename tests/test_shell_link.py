"""BDD tests: the central deploy serves so360-shell-fe at both depths module repos expect.

Module repos reach the shared shell two ways (Neonbee workspace layout):
  flat   repos (so360-help-fe):    ../so360-shell-fe     from the repo root
  nested repos (so360-insight-fe): ../../so360-shell-fe  from the repo root
The central deploy unpacks the repo at $GITHUB_WORKSPACE/app and the shell at
$GITHUB_WORKSPACE/so360-shell-fe, which only serves the flat style. Pilot dry-runs
47271957970 / 47271964231 / 47271977112 / 47272546192 died on
"ENOENT ../../../so360-shell-fe/packages/theme/src/theme.css" (from app/src).
No network."""
import os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_deploy as D  # noqa: E402

WF = os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')
THEME = os.path.join('packages', 'theme', 'src', 'theme.css')


def workspace(tmp, shell=True):
    ws = os.path.join(tmp, 'neonbee-devops', 'neonbee-devops')
    os.makedirs(os.path.join(ws, 'app', 'src'))
    if shell:
        os.makedirs(os.path.join(ws, 'so360-shell-fe', 'packages', 'theme', 'src'))
        open(os.path.join(ws, 'so360-shell-fe', THEME), 'w').write(':root{}')
    return ws


def resolves(ws, rel):
    return os.path.isfile(os.path.normpath(os.path.join(ws, 'app', 'src', rel)))


class LinkShell(unittest.TestCase):
    def test_given_a_nested_repo_import_when_linked_then_the_theme_resolves_from_app_src(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t)
            rel = '../../../so360-shell-fe/' + THEME
            self.assertFalse(resolves(ws, rel))          # the pilot failure
            D.link_shell(ws)
            self.assertTrue(resolves(ws, rel))

    def test_given_a_flat_repo_import_when_linked_then_it_still_resolves(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t)
            D.link_shell(ws)
            self.assertTrue(resolves(ws, '../../so360-shell-fe/' + THEME))

    def test_given_a_stale_link_from_an_earlier_job_when_linked_then_it_points_at_this_workspace(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t)
            outer = os.path.join(os.path.dirname(ws), 'so360-shell-fe')
            os.symlink(os.path.join(t, 'gone'), outer)
            D.link_shell(ws)
            self.assertEqual(os.path.realpath(outer), os.path.realpath(os.path.join(ws, 'so360-shell-fe')))

    def test_given_a_real_directory_in_the_way_when_linked_then_it_refuses_rather_than_build_a_stale_copy(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t)
            os.makedirs(os.path.join(os.path.dirname(ws), 'so360-shell-fe'))
            with self.assertRaises(RuntimeError):
                D.link_shell(ws)

    def test_given_no_shell_checkout_when_linked_then_nothing_is_created(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            self.assertIsNone(D.link_shell(ws))
            self.assertFalse(os.path.lexists(os.path.join(os.path.dirname(ws), 'so360-shell-fe')))


class InjectCiStubs(unittest.TestCase):
    def stub(self, ws, name='theme'):
        d = os.path.join(ws, 'app', '.ci-stubs', '@so360', name)
        os.makedirs(d)
        open(os.path.join(d, 'package.json'), 'w').write('{"name":"@so360/%s","version":"0.0.0-stub"}' % name)

    def scope(self, ws):
        d = os.path.join(ws, 'app', 'node_modules', '@so360')
        os.makedirs(d)
        return d

    def test_given_a_stub_and_no_shell_when_injected_then_the_dangling_theme_link_becomes_the_stub_dir(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            self.stub(ws)
            link = os.path.join(self.scope(ws), 'theme')
            os.symlink('../so360-shell-fe/packages/theme', link)
            self.assertFalse(os.path.exists(link))       # dangling, as after the install
            self.assertEqual(D.inject_ci_stubs(os.path.join(ws, 'app'), ws), ['@so360/theme'])
            self.assertFalse(os.path.islink(link))
            self.assertIn('0.0.0-stub', open(os.path.join(link, 'package.json')).read())

    def test_given_a_real_stale_dir_when_injected_then_it_is_replaced_by_the_stub(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            self.stub(ws)
            old = os.path.join(self.scope(ws), 'theme')
            os.makedirs(old)
            open(os.path.join(old, 'old.txt'), 'w').write('x')
            D.inject_ci_stubs(os.path.join(ws, 'app'), ws)
            self.assertFalse(os.path.exists(os.path.join(old, 'old.txt')))
            self.assertTrue(os.path.isfile(os.path.join(old, 'package.json')))

    def test_given_a_shell_checkout_when_injected_then_nothing_changes(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=True)
            self.stub(ws)
            link = os.path.join(self.scope(ws), 'theme')
            os.symlink('../so360-shell-fe/packages/theme', link)
            self.assertEqual(D.inject_ci_stubs(os.path.join(ws, 'app'), ws), [])
            self.assertTrue(os.path.islink(link))

    def test_given_no_ci_stubs_when_injected_then_nothing_changes(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            link = os.path.join(self.scope(ws), 'theme')
            os.symlink('../so360-shell-fe/packages/theme', link)
            self.assertEqual(D.inject_ci_stubs(os.path.join(ws, 'app'), ws), [])
            self.assertTrue(os.path.islink(link))

    def test_given_other_installed_so360_packages_when_injected_then_only_the_stub_name_is_touched(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            self.stub(ws)
            scope = self.scope(ws)
            other = os.path.join(scope, 'formatters')
            os.makedirs(other)
            open(os.path.join(other, 'keep.txt'), 'w').write('x')
            self.assertEqual(D.inject_ci_stubs(os.path.join(ws, 'app'), ws), ['@so360/theme'])
            self.assertTrue(os.path.isfile(os.path.join(other, 'keep.txt')))

    def test_given_a_hostile_stub_name_when_injected_then_it_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            ws = workspace(t, shell=False)
            self.stub(ws, '..evil')
            with self.assertRaises(RuntimeError):
                D.inject_ci_stubs(os.path.join(ws, 'app'), ws)


class Workflow(unittest.TestCase):
    def test_given_deploy_yml_then_unit_and_build_link_the_shell_before_installing(self):
        import yaml
        jobs = yaml.safe_load(open(WF))['jobs']
        for job in ('unit', 'build'):
            runs = [s.get('run', '') for s in jobs[job]['steps']]
            link = [i for i, r in enumerate(runs) if 'nbci_deploy.py" link-shell "$GITHUB_WORKSPACE"' in r]
            npm = [i for i, r in enumerate(runs) if 'npm ci' in r]
            self.assertTrue(link, '%s job never links the shell' % job)
            self.assertLess(link[0], npm[0], '%s job links the shell after npm ci' % job)


if __name__ == '__main__':
    unittest.main()

"""Contract for runner/contabo/provision-deployer.sh: the second nb-deploy-v2 runner on the Contabo CI host."""
import os
import re
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402

SCRIPT = os.path.join(ROOT, 'runner', 'contabo', 'provision-deployer.sh')
CTL_SCRIPT = os.path.join(ROOT, 'runner', 'controller', 'provision-deploy-runner.sh')
T = open(SCRIPT).read()
CODE = '\n'.join(l for l in T.splitlines() if not l.lstrip().startswith('#'))


def var(name, text=T):
    return re.search(r'^%s=(\S+)$' % name, text, re.M).group(1)


class GivenTheContaboDeployerScript(unittest.TestCase):
    def test_given_the_script_then_it_parses(self):
        subprocess.run(['bash', '-n', SCRIPT], check=True)

    def test_given_the_runner_then_name_user_dir_and_label_are_the_deploy_ones(self):
        self.assertEqual((var('U'), var('D'), var('NAME'), var('LABELS')),
                         ('deployer', '/opt/actions-runner-deployer-1', 'contabo-deploy-1', 'nb-deploy-v2'))
        self.assertIn('RUNNER_GROUP=${RUNNER_GROUP:-deploy}', T)

    def test_given_the_runner_version_then_it_matches_the_controller_deploy_runner(self):
        ctl = open(CTL_SCRIPT).read()
        self.assertEqual((var('V'), var('SHA')), (var('V', ctl), var('SHA', ctl)))

    def test_given_the_name_when_the_controller_sweeps_offline_runners_then_it_is_never_reaped(self):
        r = {'name': var('NAME'), 'status': 'offline', 'busy': False}
        self.assertFalse(L.stale_runner(r, set()))
        self.assertTrue(L.external_runner(r['name']))
        # HANDS_OFF_LEGACY=0 sweeps the legacy 'contabo' prefix: the external prefix must still protect it
        self.assertFalse(L.legacy_stale(r, set(), ('nbci-', 'gcp-burst-', 'contabo', 'nb-runner-')))

    def test_given_the_registration_then_the_token_comes_from_the_env_and_never_a_command_line(self):
        self.assertIn('ACTIONS_RUNNER_INPUT_TOKEN="$REG_TOKEN"', T)
        self.assertIn('ACTIONS_RUNNER_INPUT_TOKEN="$REMOVE_TOKEN"', T)
        self.assertNotIn('--token', T)
        self.assertNotRegex(T, r'echo[^\n]*\$\{?(REG|REMOVE)_TOKEN')
        self.assertIn('unset REG_TOKEN', T)

    def test_given_the_user_then_it_has_no_sudo_and_a_private_home_and_runner_dir(self):
        self.assertIn('rm -f "/etc/sudoers.d/$U"', T)
        self.assertIn("die \"$U can still run sudo\"", T)
        self.assertIn('chmod 700 "/home/$U"', T)
        self.assertIn('chmod 700 "$D"', T)
        self.assertNotRegex(T, r'NOPASSWD')

    def test_given_pr_code_runs_as_runner_then_the_script_fails_if_runner_can_read_the_deploy_runner(self):
        self.assertIn('CI_USER=runner', T)
        self.assertIn('runuser -u "$CI_USER" -- test -r "$f"; then die', T)

    def test_given_the_tool_cache_then_it_is_never_the_runner_writable_hostedtoolcache(self):
        self.assertIn('RUNNER_TOOLSDIRECTORY=$D/_tool', T)
        self.assertNotIn('/opt/hostedtoolcache', CODE)

    def test_given_the_service_then_memory_is_capped_and_it_is_sandboxed(self):
        for k in ('MemoryMax=', 'MemoryHigh=', 'PrivateTmp=yes', 'NoNewPrivileges=yes'):
            self.assertIn(k, T)

    def test_given_uninstall_then_only_the_deployer_runner_dir_is_removed(self):
        self.assertIn('case "$D" in /opt/actions-runner-deployer-1) rm -rf "$D"', T)
        self.assertNotRegex(T, r'rm -rf /opt/actions-runner-[0-9*]')


if __name__ == '__main__':
    unittest.main()

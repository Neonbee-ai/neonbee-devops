"""BDD tests: the central deploy's DRY-RUN on main (prod) makes NO network contact with any prod VM unless policy
deploy.prod_probe is true (default false). develop and qa keep exactly the steps they ran before. Pulse b4a3b772.
The deploy job's `if:` expressions are evaluated here with a small GitHub-expression subset (no network, stdlib + yaml)."""
import copy, io, json, os, re, sys, unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_deploy as D  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SCHEMA = json.load(open(os.path.join(ROOT, 'ci', 'policy.schema.json')))
STEPS = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))['jobs']['deploy']['steps']
PILOTS = POLICY['deploy']['central_pilot']
GATE = "(env.IN_BRANCH != 'main' || fromJSON(needs.route.outputs.cfg).prod_probe == true)"
NET = re.compile(r'(^|[\s;|&({$])(ssh|ssh-keyscan|rsync|curl)\s')
VM_SECRETS = re.compile(r'secrets\.(SERVER_IP|PROD_SERVER_IP|STOREFRONT_PROD_IP|INTERNAL_TOOLS_VM|HA_VM_IP|[A-Z_]*SSH_KEY)\b')


def policy_with(**deploy):
    p = copy.deepcopy(POLICY)
    p['deploy'].update(deploy)
    return p


def qa_policy(base=POLICY):
    p = copy.deepcopy(base)
    p['deploy']['central_branches'] = ['develop', 'qa', 'main']     # manual workflow_dispatch qa run
    return p


def evaluate(expr, branch, cfg):
    """GitHub `if:` subset used by deploy.yml -> bool."""
    e = expr.strip()
    if e.startswith('${{'):
        e = e[3:-2]
    e = re.sub(r"fromJSON\(needs\.route\.outputs\.cfg\)\.(\w+)", r"cfg.get('\1')", e)
    e = (e.replace('needs.route.outputs.kind', 'kind').replace('needs.route.outputs.mode', 'mode')
          .replace('env.IN_BRANCH', 'branch').replace('&&', ' and ').replace('||', ' or ')
          .replace('true', 'True').replace('false', 'False'))
    env = {'cfg': cfg, 'kind': cfg['kind'], 'mode': cfg['mode'], 'branch': branch,
           'startsWith': lambda a, b: str(a).startswith(b)}
    return bool(eval(e, {'__builtins__': {}}, env))    # nosec - fixed expressions from our own workflow file


def running(branch, cfg, strip_gate=False):
    out = []
    for s in STEPS:
        cond = s.get('if')
        if cond and strip_gate:
            cond = cond.replace(' && ' + GATE, '').replace('${{ %s }}' % GATE, '')
            cond = cond or None
            if cond and 'prod_probe != true' in cond:    # the new plan-only step did not exist before
                continue
        if cond is None or evaluate(cond, branch, cfg):
            out.append(s)
    return out


LIVE_BLOCK = re.compile(r'if \[ "\$MODE" = "live" \]; then\n.*?\n\s*fi\n', re.S)


def net_steps(steps, mode='dry-run'):
    """Steps that open a connection to the VM (or get a VM address / SSH key) in this mode. A dry-run never enters an
    `if [ "$MODE" = "live" ]; then ... fi` block, so ssh inside one is not a dry-run contact."""
    bad = []
    for s in steps:
        run = '\n'.join(l for l in (s.get('run') or '').splitlines() if not l.strip().startswith('#')) + '\n'
        if mode != 'live':
            run = LIVE_BLOCK.sub('', run)
        if NET.search(run) or VM_SECRETS.search(json.dumps(s.get('env') or {})):
            bad.append(s.get('name') or s.get('uses'))
    return bad


def cli(*argv, cfg):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {'CFG': json.dumps(cfg)}), redirect_stdout(out), redirect_stderr(err):
        rc = D.main(['nbci_deploy.py'] + list(argv))
    return rc, out.getvalue(), err.getvalue()


class PolicyFlag(unittest.TestCase):
    def test_given_the_shipped_policy_then_prod_probe_is_false_and_declared_boolean_in_the_schema(self):
        # given the shipped policy + schema; then the flag exists, is off, and is typed
        self.assertIs(POLICY['deploy']['prod_probe'], False)
        self.assertEqual(SCHEMA['properties']['deploy']['properties']['prod_probe']['type'], 'boolean')

    def test_given_main_when_resolved_then_cfg_carries_prod_probe_and_develop_cfg_is_unchanged(self):
        for r in PILOTS:
            self.assertIs(D.resolve(r, 'main', POLICY)['prod_probe'], False, r)
            self.assertIs(D.resolve(r, 'main', policy_with(prod_probe=True))['prod_probe'], True, r)
            # develop cfg has no prod_probe key at all (byte-identical resolve output)
            self.assertNotIn('prod_probe', D.resolve(r, 'develop', POLICY), r)


class FlagFalseOnMain(unittest.TestCase):
    def test_given_flag_false_when_any_pilot_runs_main_then_no_ssh_rsync_keyscan_step_runs(self):
        for r in PILOTS:
            # given the shipped policy (prod_probe false); when main resolves for this pilot
            cfg = D.resolve(r, 'main', POLICY)
            steps = running('main', cfg)
            # then no running step emits ssh / ssh-keyscan / rsync / curl or receives a VM address / SSH key secret
            self.assertEqual(net_steps(steps), [], r)
            names = [s.get('name', '') for s in steps]
            for gated in ('SSH agent', 'Target VM', 'SSH probe', 'rsync the artifact', 'Ship the Shell targets'):
                self.assertFalse(any(n.startswith(gated) for n in names), (r, gated))
            # and the plan-only step runs instead
            self.assertTrue(any(n.startswith('Prod VM plan') for n in names), r)

    def test_given_flag_false_when_the_plan_is_printed_then_it_names_secrets_and_dirs_only(self):
        for r in PILOTS:
            cfg = D.resolve(r, 'main', POLICY)
            rc, out, _ = cli('prod-vm-plan', cfg=cfg)
            self.assertEqual(rc, 0)
            self.assertIn('target VM secret: %s' % cfg['server_ip_secret'], out, r)
            self.assertIn(cfg['target_dir'], out, r)
            self.assertIsNone(re.search(r'\b\d{1,3}(\.\d{1,3}){3}\b', out), r)    # never an address
            self.assertEqual(cli('vm-contact', cfg=cfg)[1].strip(), 'false', r)

    def test_given_flag_false_when_the_swagger_step_runs_on_main_dry_run_then_it_opens_no_ssh(self):
        be = [r for r in PILOTS if D.resolve(r, 'main', POLICY)['kind'] == 'backend']
        self.assertTrue(be)
        for r in be:
            cfg = D.resolve(r, 'main', POLICY)
            self.assertEqual(cfg['mode'], 'dry-run', r)
            with mock.patch.object(D.subprocess, 'run') as run:
                cli('swagger-publish', 'root@', cfg=cfg)
            run.assert_not_called()


class FlagTrueOnMain(unittest.TestCase):
    def test_given_flag_true_when_main_runs_then_the_probe_and_rsync_dry_run_are_emitted(self):
        p = policy_with(prod_probe=True)
        for r in PILOTS:
            cfg = D.resolve(r, 'main', p)
            names = [s.get('name', '') for s in running('main', cfg)]
            self.assertTrue(any(n.startswith('SSH probe') for n in names), r)
            self.assertTrue(any(n.startswith('Target VM') for n in names), r)
            ship = 'Ship the Shell targets' if cfg['kind'] == 'vite-shell' else 'rsync the artifact'
            self.assertTrue(any(n.startswith(ship) for n in names), r)
            self.assertFalse(any(n.startswith('Prod VM plan') for n in names), r)
            self.assertEqual(cli('prod-vm-plan', cfg=cfg)[1], '', r)
            # same steps as before the gate existed
            self.assertEqual(names, [s.get('name', '') for s in running('main', cfg, strip_gate=True)], r)


class DevelopAndQaUnchanged(unittest.TestCase):
    def _same(self, branch, policy):
        for r in PILOTS:
            cfg = D.resolve(r, branch, policy)
            now = [s.get('name') or s.get('uses') for s in running(branch, cfg)]
            before = [s.get('name') or s.get('uses') for s in running(branch, cfg, strip_gate=True)]
            # then exactly the steps that ran before the gate run now (incl. the SSH probe + rsync)
            self.assertEqual(now, before, (r, branch))
            self.assertTrue(any(n.startswith('SSH probe') for n in now), (r, branch))
            self.assertEqual(cli('vm-contact', cfg=cfg)[1].strip(), 'true', (r, branch))

    def test_given_develop_when_any_pilot_runs_then_the_steps_are_identical_to_before(self):
        self._same('develop', POLICY)

    def test_given_develop_and_the_flag_true_then_nothing_changes_either(self):
        self._same('develop', policy_with(prod_probe=True))

    def test_given_a_manual_qa_dry_run_when_any_pilot_runs_then_the_steps_are_identical_to_before(self):
        self._same('qa', qa_policy())


class EveryVmStepIsGated(unittest.TestCase):
    def test_given_deploy_yml_then_every_step_that_touches_the_vm_carries_the_prod_probe_gate(self):
        for s in STEPS:
            if net_steps([s]):
                cond = s.get('if') or ''
                if 'ha_probe == true' in cond:     # the HA standby has its own opt-in flag (deploy.ha_probe, #259)
                    continue
                self.assertIn(GATE, cond, s.get('name'))

    def test_given_the_shipped_policy_then_the_ha_standby_probe_is_also_off(self):
        self.assertIs(POLICY['deploy']['ha_probe'], False)


if __name__ == '__main__':
    unittest.main()

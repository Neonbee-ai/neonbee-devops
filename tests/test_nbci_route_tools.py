"""BDD: any runner class that carries nb-route must have the tools the nb-route jobs call (gh, python3).
Root cause 2026-12-12: the PR-gate 'Every commit has a Pulse trailer' step (gh api + python3) exited 127 on a
GCP legacy-small slot (nbci-legacy-s-*), because the VM image installed python3 but not gh. Pure file checks."""
import json, os, re, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
PROV = open(os.path.join(ROOT, 'runner', 'image', 'provision.sh')).read()
GATE = open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-pr-gate.yml')).read()


def apt_packages(script):
    pk = set()
    for line in script.splitlines():
        m = re.match(r'\s*apt-get install -yq (.+)$', line)
        if m:
            pk |= {w for w in m.group(1).split() if not w.startswith('-') and re.fullmatch(r'[a-z0-9][a-z0-9.+-]*', w)}
    return pk


class GcpClassesCarryingNbRouteHaveRouteTools(unittest.TestCase):
    def test_given_a_gcp_class_with_nb_route_when_its_vm_is_provisioned_then_gh_and_python3_are_installed(self):
        route_classes = [c['name'] for c in CFG['classes'] if 'nb-route' in c.get('labels', []) and c.get('host') != 'controller']
        self.assertIn('legacy', route_classes)              # legacy (and its 'small' variant) takes nb-route overflow
        pk = apt_packages(PROV)
        for tool in ('gh', 'python3'):
            self.assertIn(tool, pk, 'runner/image/provision.sh must install %s for nb-route classes %s' % (tool, route_classes))

    def test_given_the_small_variant_when_it_boots_then_it_uses_the_same_provision_script(self):
        # nbci-legacy-s-* VMs are the legacy class 'small' block: same labels, same provision.sh (only machine/slots differ)
        small = next(c for c in CFG['classes'] if c['name'] == 'legacy')['small']
        self.assertFalse({'labels', 'startup_script', 'provision'} & set(small))


class PulseTrailerStepFailsClearlyWithoutTools(unittest.TestCase):
    def test_given_a_runner_without_gh_or_python3_when_the_trailer_step_runs_then_it_errors_naming_the_tool_first(self):
        step = GATE[GATE.index('- name: Every commit has a Pulse trailer'):]
        run = step[step.index('run: |'):]
        guard = run.index('for t in gh python3; do command -v')
        self.assertLess(guard, run.index('gh api --paginate'))
        self.assertIn('::error::', run[guard:run.index('gh api --paginate')])


if __name__ == '__main__':
    unittest.main()

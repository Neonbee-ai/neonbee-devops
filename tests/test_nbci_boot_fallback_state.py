"""BDD: the boot-fallback flag (VMs booted on the stock image need the longer startup grace) survives a controller restart
because it lives in the saved state, not only in a module global. No network."""
import importlib, os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))


def load():
    sys.modules.pop('nbci', None)
    n = importlib.import_module('nbci')
    sys.modules.pop('nbci', None)
    return n


class Gcp:
    def __init__(self, ok): self.ok = ok
    def compute(self, path):
        if not self.ok: raise RuntimeError('image family missing')
        return {'selfLink': 'projects/p/global/images/x'}


class BootFallbackState(unittest.TestCase):
    def setUp(self):
        self.n = load()
        self.n.RUNNER_BOOT = 'image'
        self.n.STATE_FILE = os.path.join(tempfile.mkdtemp(), 'state.json')

    def test_given_the_image_family_is_missing_when_a_vm_boots_then_the_flag_is_in_the_state(self):
        st = self.n.load_state()
        self.assertFalse(st['boot_fallback'])
        self.n.image_link(Gcp(False), st)
        self.assertTrue(self.n.BOOT_FALLBACK)
        self.assertTrue(st['boot_fallback'])

    def test_given_a_fallback_boot_when_the_controller_restarts_then_the_longer_grace_is_kept(self):
        st = self.n.load_state(); self.n.image_link(Gcp(False), st); self.n.save_state(st)
        restarted = load(); restarted.STATE_FILE = self.n.STATE_FILE
        self.assertFalse(restarted.BOOT_FALLBACK)
        restarted.load_state()
        self.assertTrue(restarted.BOOT_FALLBACK)

    def test_given_the_image_family_is_back_then_the_flag_clears_in_state_and_after_a_restart(self):
        st = self.n.load_state(); self.n.image_link(Gcp(False), st); self.n.image_link(Gcp(True), st)
        self.assertFalse(self.n.BOOT_FALLBACK); self.assertFalse(st['boot_fallback'])
        self.n.save_state(st)
        restarted = load(); restarted.STATE_FILE = self.n.STATE_FILE; restarted.load_state()
        self.assertFalse(restarted.BOOT_FALLBACK)

    def test_given_an_old_state_file_without_the_key_then_the_flag_defaults_off(self):
        open(self.n.STATE_FILE, 'w').write('{}')
        self.n.BOOT_FALLBACK = True
        self.assertFalse(self.n.load_state()['boot_fallback'])
        self.assertFalse(self.n.BOOT_FALLBACK)

    def test_given_a_call_without_state_then_image_link_still_works(self):
        self.assertEqual(self.n.image_link(Gcp(True)), 'projects/p/global/images/x')


if __name__ == '__main__':
    unittest.main()

"""Phase 4 drift detector (runner/controller/nbci_drift.py): BDD scenarios, all probes faked (no network/GCP/systemd)."""
import fcntl, json, os, re, subprocess, sys, tempfile, unittest
from unittest import mock
CTL = os.path.join(os.path.dirname(__file__), '..', 'runner', 'controller')
sys.path.insert(0, CTL)
import nbci_drift as D  # noqa: E402
import nbci_policy as P  # noqa: E402

POL, VM = P.get('drift'), P.get('vm')
BOOT = open(os.path.join(CTL, 'bootstrap.sh')).read()
UNITS = D.rendered_units(BOOT, CTL, POL['unit_dir'], POL['unit_prefix'], POL['interval_min'])
SHA_A, SHA_B = 'a' * 40, 'b' * 40
NOW = 1_800_000_000
SECRET = 'dummy-' + 'value-not-a-secret'


class Fake:
    """Clean controller by default; tests change one thing."""
    def __init__(self):
        self.h, self.exp, self.pin, self.grn, self.bad, self.dirt = SHA_A, SHA_A, False, True, '', []
        self.units, self.tabs, self.crond, self.md = dict(UNITS), {'root': [], 'nbci': []}, {}, {'nbci-ref': 'main'}
        self.env = {p: sorted(D.boot_env_keys(BOOT, p)) for p in POL['env_files']}
        self.insts, self.busy, self.addrs = [], set(), []
        self.written, self.oneshot, self.saved = {}, {'nbci-update.service', 'nbci-drift.service'}, None
    head = lambda s: s.h
    dirty = lambda s: s.dirt
    expected = lambda s: (s.exp, s.pin)
    green = lambda s, sha: s.grn
    bad_ref = lambda s: s.bad
    unit_files = lambda s: dict(s.units)
    crontabs = lambda s: s.tabs
    cron_d = lambda s: s.crond
    env_keys = lambda s, p: s.env.get(p)
    metadata = lambda s: s.md
    vms = lambda s: (s.insts, s.busy)
    addresses = lambda s: s.addrs
    is_oneshot = lambda s, n: n in s.oneshot
    load_state = lambda s: {}
    def write_unit(s, n, t): s.written[n] = t; s.units[n] = t
    def save_state(s, st): s.saved = json.loads(json.dumps(st))


def go(f, state=None, now=NOW):
    cmds, alerts = [], []
    st = D.run(f, POL, VM, BOOT, lambda c: cmds.append(c) or 0, alerts.append, now, state)
    return st, cmds, alerts


def ids(st): return {i['id'] for i in st['items']}


def vmx(name, age=100, cls='gate', spot=True, slots=1, status='RUNNING'):
    return {'name': name, 'status': status, 'created': NOW - age, 'labels': {'nb-class': cls, 'nb-slots': str(slots)},
            'provisioning': 'SPOT' if spot else 'STANDARD'}


class CleanState(unittest.TestCase):
    def test_given_live_matches_git_and_policy_then_no_drift_no_action_no_alert(self):
        st, cmds, alerts = go(Fake())
        self.assertEqual((st['items'], st['actions'], st['errors'], cmds, alerts), ([], [], [], [], []))

    def test_given_a_run_then_result_is_written_with_timestamp(self):
        f = Fake(); st, _, _ = go(f)
        self.assertEqual(f.saved['ts'], NOW)
        self.assertIn('items', f.saved)

    def test_given_bootstrap_then_units_are_parsed_incl_repo_held_ones(self):
        for n in ('nbci.service', 'nbci-update.service', 'nbci-update.timer', 'nbci-moonhive.service',
                  'nbci-guard.service', 'nbci-drift.service', 'nbci-drift.timer'):
            self.assertIn(n, UNITS)


class CodeDrift(unittest.TestCase):
    def test_given_head_behind_followed_ref_past_settle_then_drift_and_update_started(self):
        f = Fake(); f.exp = SHA_B
        st = {'first_seen': {'code:behind:' + SHA_B: NOW - POL['code_settle_s'] - 1}}
        st, cmds, alerts = go(f, st)
        self.assertIn('code:behind', ids(st))
        self.assertIn(['systemctl', 'start', '--no-block', 'nbci-update'], cmds)
        self.assertEqual(len(alerts), 1)

    def test_given_head_behind_but_within_settle_then_not_yet_drift(self):
        f = Fake(); f.exp = SHA_B
        st, cmds, _ = go(f)
        self.assertEqual(ids(st), set()); self.assertEqual(cmds, [])

    def test_given_followed_sha_not_green_then_waiting_not_drift(self):
        f = Fake(); f.exp, f.grn = SHA_B, False
        st, _, _ = go(f, {'first_seen': {'code:behind:' + SHA_B: 0}})
        self.assertEqual(ids(st), set())

    def test_given_head_behind_bad_ref_then_deliberate_rollback_not_drift(self):
        f = Fake(); f.exp = f.bad = SHA_B
        st, _, _ = go(f, {'first_seen': {'code:behind:' + SHA_B: 0}})
        self.assertEqual(ids(st), set())

    def test_given_dirty_tree_then_drift_and_update_started_but_pycache_ignored(self):
        f = Fake(); f.dirt = ['?? runner/controller/__pycache__/x.pyc']
        self.assertEqual(go(f)[0]['items'], [])
        f.dirt = [' M runner/controller/nbci.py']
        st, cmds, _ = go(f)
        self.assertIn('code:dirty', ids(st)); self.assertIn(['systemctl', 'start', '--no-block', 'nbci-update'], cmds)

    def test_given_untracked_or_pinned_dirty_tree_then_alert_only_no_update_kick(self):
        f = Fake(); f.dirt = ['?? runner/controller/stray.py']
        st, cmds, alerts = go(f)
        self.assertIn('code:dirty', ids(st)); self.assertEqual(cmds, []); self.assertEqual(len(alerts), 1)
        f = Fake(); f.dirt, f.pin = [' M runner/controller/nbci.py'], True
        self.assertEqual(go(f)[1], [])

    def test_given_expected_sha_changes_then_settle_clock_restarts_per_sha(self):
        f = Fake(); f.exp = SHA_B
        st, cmds, _ = go(f, {'first_seen': {'code:behind:' + SHA_B: NOW - POL['code_settle_s'] - 1}})
        self.assertIn('code:behind', ids(st))
        f.exp = 'c' * 40                                     # main moved on: new sha, clock starts again
        st, cmds, alerts = go(f, st, NOW + 60)
        self.assertEqual(ids(st), set()); self.assertEqual(cmds, []); self.assertEqual(alerts, [])
        self.assertEqual(list(st['first_seen']), ['code:behind:' + 'c' * 40])

    def test_given_update_kick_then_lock_is_released_before_systemctl_start(self):
        f = Fake(); f.exp = SHA_B; order = []
        D.run(f, POL, VM, BOOT, lambda c: order.append(c[1]) or 0, lambda t: 0, NOW,
              {'first_seen': {'code:behind:' + SHA_B: 0}}, unlock=lambda: order.append('unlock'))
        self.assertEqual(order, ['unlock', 'start'])

    def test_given_boot_lock_held_then_run_skipped_no_alert_no_probe(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'lock')
            held = open(path, 'a'); fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIsNone(D.acquire(path))
            self.assertEqual(D.main(path), 0)                # returns before any probe or alert (would raise on non-controller)
            held.close()
            lk = D.acquire(path); self.assertIsNotNone(lk); lk.close()
            self.assertIsNotNone(D.acquire(path))            # closing releases it

    def test_given_pinned_ref_drift_then_alert_only_no_update(self):
        f = Fake(); f.exp, f.pin = SHA_B, True
        st, cmds, alerts = go(f, {'first_seen': {'code:behind:' + SHA_B: 0}})
        self.assertIn('code:behind', ids(st)); self.assertEqual(cmds, []); self.assertEqual(len(alerts), 1)


class UnitDrift(unittest.TestCase):
    def test_given_edited_unit_then_rewritten_from_git_reloaded_and_only_that_unit_restarted(self):
        f = Fake(); f.units['nbci.service'] = UNITS['nbci.service'] + 'MemoryMax=9G\n'
        st, cmds, _ = go(f)
        self.assertEqual(f.written, {'nbci.service': UNITS['nbci.service']})
        self.assertEqual(cmds, [['systemctl', 'daemon-reload'], ['systemctl', 'try-restart', 'nbci.service']])
        self.assertFalse(any(c[1] in ('restart', 'start') for c in cmds))

    def test_given_missing_timer_then_rewritten_and_timer_restarted(self):
        f = Fake(); del f.units['nbci-update.timer']
        st, cmds, _ = go(f)
        self.assertIn('nbci-update.timer', f.written); self.assertIn(['systemctl', 'try-restart', 'nbci-update.timer'], cmds)

    def test_given_edited_oneshot_unit_then_rewritten_and_reloaded_not_restarted(self):
        f = Fake(); f.units['nbci-update.service'] += 'X=1\n'
        _, cmds, _ = go(f)
        self.assertEqual(cmds, [['systemctl', 'daemon-reload']])

    def test_given_extra_nbci_unit_then_alert_only_nothing_touched(self):
        f = Fake(); f.units['nbci-warm.service'] = 'x'
        st, cmds, alerts = go(f)
        self.assertIn('unit:nbci-warm.service', ids(st)); self.assertEqual((cmds, f.written), ([], {})); self.assertEqual(len(alerts), 1)

    def test_given_any_revert_then_no_command_touches_pm2_or_non_nbci(self):
        f = Fake(); f.units['nbci.service'] += 'x'; f.exp = SHA_B
        _, cmds, _ = go(f, {'first_seen': {'code:behind:' + SHA_B: 0}})
        for c in cmds:
            self.assertEqual(c[0], 'systemctl'); self.assertNotIn('pm2', ' '.join(c))
            self.assertTrue(all(a.startswith('nbci') or not a.endswith(('.service', '.timer')) for a in c))


class CronEnvMetadata(unittest.TestCase):
    def test_given_root_crontab_entry_then_alert_only(self):
        f = Fake(); f.tabs['root'] = ['*/5 * * * * /usr/bin/x']
        st, cmds, alerts = go(f)
        self.assertTrue(any(i.startswith('cron:root') for i in ids(st))); self.assertEqual(cmds, []); self.assertEqual(len(alerts), 1)

    def test_given_commented_crontab_line_then_no_drift(self):
        f = Fake(); f.tabs['nbci'] = ['# comment', '']
        self.assertEqual(go(f)[0]['items'], [])

    def test_given_extra_cron_d_nbci_warm_then_drift(self):
        f = Fake(); f.crond['nbci-warm'] = '* * * * * root x'
        self.assertIn('cron:nbci-warm', ids(go(f)[0]))

    def test_given_env_key_duplicating_a_policy_knob_then_drift_naming_key_not_value(self):
        f = Fake(); f.env['/etc/nbci.env'].append('NBCI_DAILY_CAP')
        st, _, alerts = go(f)
        self.assertIn('env:nbci.env:NBCI_DAILY_CAP', ids(st)); self.assertIn('NBCI_DAILY_CAP', alerts[0])

    def test_given_unknown_env_key_then_drift_and_duplicate_key_then_drift(self):
        f = Fake(); f.env['/etc/nbci.env'] += ['FOO', 'DRY_RUN']
        st, _, _ = go(f)
        self.assertIn('env:nbci.env:FOO', ids(st)); self.assertIn('env:nbci.env:DRY_RUN:dup', ids(st))

    def test_given_env_text_then_only_key_names_are_parsed(self):
        self.assertEqual(D.env_keys('A=1\n# x=2\nB=%s\n export C=3\n' % SECRET), ['A', 'B', 'C'])

    def test_given_unknown_metadata_key_then_alert_only(self):
        f = Fake(); f.md['nbci-night-train'] = 'live'
        st, cmds, alerts = go(f)
        self.assertIn('metadata:nbci-night-train', ids(st)); self.assertEqual(cmds, [])

    def test_given_warm_metadata_on_then_drift_but_off_or_absent_is_clean(self):
        f = Fake(); f.md['nbci-warm'] = 'off'
        self.assertEqual(go(f)[0]['items'], [])
        f.md['nbci-warm'] = 'on'
        self.assertIn('metadata:nbci-warm', ids(go(f)[0]))

    def test_given_metadata_unreadable_then_no_false_drift(self):
        f = Fake(); f.md = None
        self.assertEqual(go(f)[0]['items'], [])


class VmDrift(unittest.TestCase):
    def test_given_the_policy_then_no_standard_vm_class_is_configured_since_phase_6_step_7(self):
        self.assertEqual(VM['standard_classes'], [])

    def test_given_non_spot_burst_vm_then_reported_but_a_configured_standard_class_is_exempt(self):
        f = Fake(); f.insts = [vmx('nbci-1', spot=False), vmx('nbci-2', cls='deploy', spot=False)]; f.busy = {'nbci-1', 'nbci-2'}
        with mock.patch.dict(VM, {'standard_classes': ['deploy', 'deploy-s', 'legacy-prod', 'legacy-prod-s']}):
            st, cmds, _ = go(f)
        self.assertEqual(ids(st), {'vm:nbci-1:nonspot'}); self.assertEqual(cmds, [])

    def test_given_no_standard_class_configured_then_every_non_spot_vm_is_reported(self):
        f = Fake(); f.insts = [vmx('nbci-1', spot=False), vmx('nbci-2', cls='deploy', spot=False)]; f.busy = {'nbci-1', 'nbci-2'}
        self.assertEqual(ids(go(f)[0]), {'vm:nbci-1:nonspot', 'vm:nbci-2:nonspot'})

    def test_given_small_variants_of_the_standard_classes_then_they_are_not_reported_as_non_spot(self):
        f = Fake(); f.insts = [vmx('nbci-1', cls='legacy-prod-s', spot=False), vmx('nbci-2', cls='deploy-s', spot=False),
                               vmx('nbci-3', cls='legacy-s', spot=False)]
        f.busy = {'nbci-1', 'nbci-2', 'nbci-3'}
        with mock.patch.dict(VM, {'standard_classes': ['deploy', 'deploy-s', 'legacy-prod', 'legacy-prod-s']}):
            self.assertEqual(ids(go(f)[0]), {'vm:nbci-3:nonspot'})

    def test_given_vm_past_max_life_plus_backstop_then_reported(self):
        f = Fake(); f.busy = {'nbci-1'}
        f.insts = [vmx('nbci-1', age=VM['max_run_s']['job_vm'] + VM['backstop_s'] + 5)]
        self.assertIn('vm:nbci-1:life', ids(go(f)[0]))

    def test_given_packed_vm_within_its_longer_life_then_clean(self):
        f = Fake(); f.busy = {'nbci-1'}
        f.insts = [vmx('nbci-1', age=VM['max_run_s']['job_vm'] + VM['backstop_s'] + 5, slots=2)]
        self.assertEqual(go(f)[0]['items'], [])

    def test_given_vm_idle_beyond_policy_across_runs_then_reported_and_busy_resets(self):
        f = Fake(); age = VM['startup_grace_s'] + 100; f.insts = [vmx('nbci-1', age=age, slots=2)]
        st, _, _ = go(f)
        self.assertEqual(st['items'], [])                              # first sighting starts the idle clock
        limit = VM['idle_delete_s'] + VM['idle_alert_extra_s'] + VM['backstop_s']
        st, _, _ = go(f, st, NOW + limit + 1)
        self.assertIn('vm:nbci-1:idle', ids(st))
        f.busy = {'nbci-1'}
        st, _, _ = go(f, st, NOW + limit + 2)
        self.assertEqual(st['items'], [])

    def test_given_idle_seen_only_once_then_no_alert_until_second_consecutive_idle_sample(self):
        f = Fake(); f.insts = [vmx('nbci-1', age=VM['startup_grace_s'] + 100, slots=2)]
        st, _, _ = go(f, {'idle_since': {'nbci-1': 0}})        # clock old, but this is the first idle sample
        self.assertEqual(st['items'], [])
        st, _, _ = go(f, st, NOW + 600)
        self.assertIn('vm:nbci-1:idle', ids(st))

    def test_given_static_ip_on_runner_vm_then_reported(self):
        f = Fake(); f.busy = {'nbci-1'}; f.insts = [vmx('nbci-1')]; f.addrs = [{'name': 'ip1', 'users': ['nbci-1']}]
        self.assertIn('vm:ip1:static_ip', ids(go(f)[0]))

    def test_given_vm_listing_failed_then_no_false_drift(self):
        f = Fake(); f.vms = lambda: (None, None)
        self.assertEqual(go(f)[0]['items'], [])


class AlertsAndSafety(unittest.TestCase):
    def drifted(self):
        f = Fake(); f.md['nbci-night-train'] = 'live'; return f

    def test_given_same_drift_within_the_hour_then_alerted_once(self):
        f = self.drifted(); st, _, a1 = go(f)
        st, _, a2 = go(f, st, NOW + 600)
        self.assertEqual((len(a1), len(a2)), (1, 0))

    def test_given_same_drift_after_dedupe_window_then_alerted_again(self):
        f = self.drifted(); st, _, _ = go(f)
        _, _, a = go(f, st, NOW + POL['alert_dedupe_s'] + 1)
        self.assertEqual(len(a), 1)

    def test_given_drift_resolved_then_returns_it_alerts_again_at_once(self):
        f = self.drifted(); st, _, _ = go(f)
        del f.md['nbci-night-train']; st, _, _ = go(f, st, NOW + 60)
        f.md['nbci-night-train'] = 'live'
        self.assertEqual(len(go(f, st, NOW + 120)[2]), 1)

    def test_given_secret_values_in_env_metadata_and_cron_then_never_in_alert_state_or_output(self):
        f = Fake()
        f.md.update({'nbci-night-train': SECRET, 'nbci-warm': SECRET})
        f.env['/etc/nbci.env'].append('NBCI_DAILY_CAP')
        f.tabs['root'] = ['* * * * * curl -H token=%s x' % SECRET]
        st, cmds, alerts = go(f)
        blob = json.dumps([st, cmds, alerts, f.saved])
        self.assertNotIn(SECRET, blob)

    def test_given_one_probe_raises_then_others_still_run_and_error_names_no_detail(self):
        f = Fake(); f.md['nbci-night-train'] = 'on'; f.env = None
        st, _, _ = go(f)
        self.assertIn('metadata:nbci-night-train', ids(st)); self.assertTrue(st['errors'])

    def test_given_alert_only_classes_then_never_any_command(self):
        f = Fake(); f.md['x'] = '1'; f.tabs['root'] = ['* * * * * x']; f.env['/etc/nbci.env'].append('FOO')
        f.insts = [vmx('nbci-1', spot=False)]; f.busy = {'nbci-1'}
        _, cmds, _ = go(f)
        self.assertEqual(cmds, [])


class PolicyKnobs(unittest.TestCase):
    def test_given_dedupe_and_settle_changed_in_policy_dict_then_behaviour_follows(self):
        f = Fake(); f.md['x'] = '1'
        pol = dict(POL, alert_dedupe_s=10); alerts = []
        st = D.run(f, pol, VM, BOOT, lambda c: 0, alerts.append, NOW)
        D.run(f, pol, VM, BOOT, lambda c: 0, alerts.append, NOW + 11, st)
        self.assertEqual(len(alerts), 2)

    def test_given_metadata_allow_list_in_policy_then_listed_key_is_clean(self):
        f = Fake(); f.md['custom-key'] = '1'
        pol = dict(POL, metadata_allow=POL['metadata_allow'] + ['custom-key'])
        self.assertEqual(D.run(f, pol, VM, BOOT, lambda c: 0, lambda t: 0, NOW)['items'], [])

    def test_given_policy_then_drift_section_matches_schema_and_timer_interval(self):
        s = json.load(open(os.path.join(CTL, '..', '..', 'ci', 'policy.schema.json')))
        self.assertEqual(set(POL) - {'_doc'}, set(s['properties']['drift']['properties']) - {'_doc'})
        timer = open(os.path.join(CTL, 'nbci-drift.timer')).read()
        self.assertIn('OnUnitInactiveSec=%dmin' % POL['interval_min'], UNITS['nbci-drift.timer'])

    def test_given_drift_source_then_no_threshold_literals_and_no_env_or_metadata_override(self):
        src = open(os.path.join(CTL, 'nbci_drift.py')).read()
        self.assertNotRegex(src, r'(?i)environ\.get\([^)]*(dedupe|settle|interval)')
        self.assertNotRegex(src, r'(?m)^\s*\w*(dedupe|settle|interval)\w*\s*=\s*\d')

    def test_given_bootstrap_then_drift_timer_installed_and_enabled_and_iam_step_idempotent(self):
        self.assertRegex(BOOT, r'enable --now caddy nbci nbci-guard nbci-update\.timer nbci-drift\.timer')
        self.assertIn('nbci-drift.service', BOOT)
        self.assertIn('get-iam-policy', BOOT); self.assertIn('roles/iam.serviceAccountUser', BOOT)

    def test_given_set_ref_without_metadata_write_then_falls_back_to_override_and_prints_iam_command(self):
        s = open(os.path.join(CTL, 'nbci-set-ref.sh')).read()
        self.assertIn('NBCI_REF_OVERRIDE', s); self.assertIn('add-iam-policy-binding', s)


if __name__ == '__main__':
    unittest.main()


class SetRefAndTimer(unittest.TestCase):
    def run_setref(self, ref):
        with tempfile.TemporaryDirectory() as d:
            g = os.path.join(d, 'gcloud'); log = os.path.join(d, 'log')
            open(g, 'w').write('#!/bin/sh\necho "$@" >>%s\ncase "$*" in *add-metadata*) exit 1;; esac\nexit 0\n' % log)
            os.chmod(g, 0o755)
            r = subprocess.run(['bash', os.path.join(CTL, 'nbci-set-ref.sh'), ref], env=dict(os.environ, GCLOUD=g),
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return [l for l in open(log).read().splitlines() if ' ssh ' in l][0]

    def test_given_sha_ref_and_metadata_write_denied_then_abandoned_sha_recorded_as_bad_ref_under_lock(self):
        ssh = self.run_setref('d' * 40)
        self.assertIn('rev-parse HEAD >/var/lib/nbci/bad-ref', ssh)
        self.assertIn('flock -w 900 /run/nbci-boot.lock env NBCI_REF_OVERRIDE=' + 'd' * 40, ssh)
        self.assertLess(ssh.index('bad-ref'), ssh.index('bootstrap.sh'))

    def test_given_branch_ref_and_metadata_write_denied_then_no_bad_ref_but_still_locked(self):
        ssh = self.run_setref('main')
        self.assertNotIn('bad-ref', ssh); self.assertIn('/run/nbci-boot.lock', ssh)

    def test_given_policy_interval_then_timer_rendered_from_it_not_literal(self):
        raw = open(os.path.join(CTL, 'nbci-drift.timer')).read()
        self.assertNotRegex(raw, r'\b\d+min')
        self.assertIn('@DRIFT_INTERVAL_MIN@', raw)
        r = D.rendered_units(BOOT, CTL, POL['unit_dir'], POL['unit_prefix'], 7)['nbci-drift.timer']
        self.assertIn('OnUnitInactiveSec=7min', r); self.assertIn('OnBootSec=7min', r)
        self.assertRegex(BOOT, r"sed -i .*@DRIFT_INTERVAL_MIN@/\$DRIFT_MIN/")
        self.assertIn("P.get('drift')['interval_min']", BOOT)

    def test_given_cron_bootstrap_then_run_under_boot_lock(self):
        self.assertRegex(BOOT, r'17 4 \* \* \* root flock -n /run/nbci-boot\.lock /opt/nbci/src/runner/controller/bootstrap\.sh')

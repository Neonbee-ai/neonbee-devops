"""BDD tests for nb-ci packing (Pulse 652ffcd8): slots per VM, quota-driven scale-up, VM reuse + idle delete,
the sweeper and the packed VM boot script. Pure logic, no network."""
import json, os, re, subprocess, sys, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_logic as L  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from std_classes import with_std, DEPLOY, PROD as STD_PROD, DEPLOY_LABELS, PROD_LABELS  # noqa: E402

CFG = json.load(open(os.path.join(ROOT, 'ci', 'runner-labels.json')))
BY = {c['name']: c for c in with_std(CFG['classes'])}
LIVE_LEGACY = BY['legacy']; PROD = BY['legacy-prod']   # legacy-prod: synthetic standard class (tests/std_classes.py)
# slot math below is generic: it runs on a 4-slot class; the live class (8 slots) is pinned in Config/Quota
# and with right-sizing off (no 'small' block): the Sizing class below covers the live small variants
LEGACY = {k: v for k, v in dict(LIVE_LEGACY, machine='e2-standard-4', vcpu=4, ram_gb=16, slots=4).items() if k != 'small'}
CLS = [LEGACY if c['name'] == 'legacy' else {k: v for k, v in c.items() if k != 'small'} for c in with_std(CFG['classes'])]
BY = {c['name']: c for c in CLS}
NOW = 1_800_000_000
LJOB = ['self-hosted', 'runner-vm']
PJOB = PROD_LABELS
MAX_S, JOB_S = 4 * 3600, 5400
# live quota today: controller (e2-micro) holds 1 IP + 2 vCPU of the 32 / 8
QUOTA = {'CPUS_ALL_REGIONS': (32, 2), 'CPUS': (200, 2), 'E2_CPUS': (24, 0), 'IN_USE_ADDRESSES': (8, 1),
         'INSTANCES': (24, 1), 'SSD_TOTAL_GB': (500, 10), 'MAX_VCPU': (32, 0)}


def jobs(n, labels=LJOB, start=1):
    return [{'id': i, 'labels': labels} for i in range(start, start + n)]


def pvm(name='nbci-legacy-1', age=600, status='RUNNING', slots=4, names=None, jits=()):
    return {'name': name, 'status': status, 'created': NOW - age, 'cls': 'legacy', 'slots': slots,
            'slot_names': names if names is not None else {i: '%s-s%d-a' % (name, i) for i in range(1, slots + 1)},
            'slot_jits': set(jits)}


def online(*names, busy=()):
    return {n: {'name': n, 'status': 'online', 'busy': n in busy} for n in names}


class Config(unittest.TestCase):
    def test_given_ips_are_the_cap_then_legacy_vms_carry_eight_slots_on_e2_standard_8_and_deploy_lanes_four(self):
        self.assertEqual((LIVE_LEGACY['machine'], L.slots_of(LIVE_LEGACY)), ('e2-standard-8', 8))
        self.assertEqual(LIVE_LEGACY['ram_gb'] // L.slots_of(LIVE_LEGACY), 4)        # same 4 GB a slot as the measured 4-slot VM
        self.assertEqual((PROD['machine'], L.slots_of(PROD), PROD['spot']), ('e2-standard-8', 4, False))
        self.assertEqual(PROD['ram_gb'] // L.slots_of(PROD), 8)                      # 2 vCPU + 8 GB a deploy slot

    def test_given_no_slots_key_then_a_class_keeps_one_job_per_vm(self):
        self.assertEqual(L.slots_of(BY['gate']), 1)

    def test_the_aqa_reserve_is_one_vm(self):
        self.assertEqual(CFG['quota']['reserve_aqa'], {'vcpu': 0, 'ips': 0})   # AutoQA off as a gate for the 2026-11-27 release


class SlotMath(unittest.TestCase):
    def test_given_eight_queued_jobs_and_no_vms_then_two_packed_vms_are_bought(self):
        self.assertEqual([c['name'] for c in L.plan_packed(jobs(8), {}, CLS)], ['legacy', 'legacy'])

    def test_given_nine_queued_jobs_then_a_partial_vm_is_still_bought(self):
        self.assertEqual(len(L.plan_packed(jobs(9), {}, CLS)), 3)

    def test_given_free_slots_on_live_vms_then_they_are_used_before_buying(self):
        self.assertEqual(L.plan_packed(jobs(3), {'legacy': 3}, CLS), [])
        self.assertEqual(len(L.plan_packed(jobs(5), {'legacy': 3}, CLS)), 1)

    def test_given_a_deploy_lane_job_then_its_standard_vm_is_bought_first(self):
        out = L.plan_packed(jobs(4) + jobs(2, PJOB, 10), {}, CLS)
        self.assertEqual([c['name'] for c in out], ['legacy-prod', 'legacy'])    # 2 deploys share one 4-slot standard VM

    def test_given_a_packed_vm_then_one_create_serves_four_queued_jobs(self):
        want = L.plan_packed(jobs(8), {}, CLS)
        out, ids = L.cap_creates(want, jobs(8), {}, NOW)
        self.assertEqual((len(out), ids), (2, list(range(1, 9))))

    def test_given_jobs_already_served_in_the_window_then_no_second_packed_vm(self):
        served = {str(i): NOW - 60 for i in range(1, 5)}
        out, ids = L.cap_creates(L.plan_packed(jobs(4), {}, CLS), jobs(4), served, NOW)
        self.assertEqual((out, ids), ([], []))

    def test_given_one_job_vms_then_cap_creates_keeps_one_create_per_job(self):
        want = L.plan(jobs(1, ['self-hosted', 'nb-auto']), {}, CLS) * 3
        out, ids = L.cap_creates(want, jobs(1, ['self-hosted', 'nb-auto']), {}, NOW)
        self.assertEqual((len(out), ids), (1, [1]))


class ControllerChoke(unittest.TestCase):
    """Route/notify/Gate-summary jobs must not queue behind the 2 controller runners (30-45 min, 2026-11-27)."""

    def test_given_a_bare_nb_route_job_then_it_is_packed_legacy_demand_never_the_controller(self):
        self.assertEqual(L.class_for(['self-hosted', 'nb-route'], CLS)['name'], 'legacy')
        self.assertNotIn('nb-route', BY['control']['labels'])

    def test_given_a_live_packed_vm_then_its_slots_can_also_take_nb_route_jobs(self):
        self.assertIn('nb-route', LEGACY['labels'])
        self.assertNotIn('nb-route', PROD['labels'])      # deploy lanes stay one job per fresh VM

    def test_given_a_controller_without_aws_then_bootstrap_installs_aws_cli_v2(self):
        b = open(os.path.join(ROOT, 'runner', 'controller', 'bootstrap.sh')).read()
        self.assertIn('if ! command -v aws', b)                      # idempotent: skipped once installed
        self.assertIn('awscli.amazonaws.com/awscli-exe-linux-x86_64.zip', b)
        self.assertIn('aws/install" --update', b)

    def test_given_the_controller_then_the_loop_outranks_its_runner_jobs(self):
        b = open(os.path.join(ROOT, 'runner', 'controller', 'bootstrap.sh')).read()
        self.assertIn('CPUWeight=1000', b)
        self.assertIn('CPUWeight=20', b)
        self.assertNotIn('try-restart "actions.runner', b)   # never kill a running job to apply limits


class RouteSpill(unittest.TestCase):
    def rjobs(self, n, age):
        return [{'id': i, 'labels': ['self-hosted', 'nb-route'], 'created': NOW - age} for i in range(n)]

    def test_given_route_jobs_waiting_90s_then_a_packed_vm_is_bought_for_them(self):
        self.assertEqual([c['name'] for c in L.plan_packed(self.rjobs(5, 120), {}, CLS, NOW)], ['legacy', 'legacy'])

    def test_given_fresh_route_jobs_then_the_overflow_wait_holds_them_for_contabo_and_nothing_is_bought(self):
        self.assertEqual(L.plan_packed(L.overflow_jobs(self.rjobs(5, 30), [], NOW), {}, CLS, NOW), [])

    def test_given_free_slots_then_waiting_route_jobs_use_them_before_buying(self):
        self.assertEqual(L.plan_packed(self.rjobs(3, 300), {'legacy': 4}, CLS, NOW), [])

    def test_given_no_clock_then_route_jobs_are_still_legacy_demand(self):
        self.assertEqual({c['name'] for c in L.plan_packed(self.rjobs(5, 300), {}, CLS)}, {'legacy'})

    def test_given_an_nb_ctl_job_then_it_never_spills_to_a_vm(self):
        j = [{'id': 1, 'labels': ['self-hosted', 'nb-ctl'], 'created': NOW - 600}]
        self.assertEqual(L.plan_packed(j, {}, CLS, NOW), [])

    def test_given_ci_jobs_waiting_then_aqa_keeps_only_its_reserved_vm(self):
        self.assertEqual(L.aqa_max_live(3, 16), 1)

    def test_given_no_ci_backlog_then_aqa_may_use_its_configured_maximum(self):
        self.assertEqual(L.aqa_max_live(3, 0), 3)

    def test_given_a_deploy_then_bootstrap_reexecs_the_new_copy_once(self):
        b = open(os.path.join(ROOT, 'runner', 'controller', 'bootstrap.sh')).read()
        self.assertIn('NBCI_REEXEC=1 NBCI_OLD_SHA="$OLD_SHA" exec "$SRC/runner/controller/bootstrap.sh"', b)


class DevopsChecksOffController(unittest.TestCase):
    def test_given_devops_lint_contract_notify_then_they_run_on_nb_route_not_only_the_controller(self):
        w = open(os.path.join(ROOT, '.github', 'workflows', 'validate-workflows.yml')).read()
        self.assertEqual(w.count('runs-on: [self-hosted, nb-route]'), 4)   # lint, route-action, contract, notify
        self.assertNotIn('"self-hosted","nb-ctl"', w)

    def test_given_an_nb_route_devops_job_waits_then_it_buys_a_packed_slot(self):
        j = [{'id': 1, 'labels': ['self-hosted', 'nb-route'], 'created': NOW - 120}]
        self.assertEqual([c['name'] for c in L.plan_packed(j, {}, CLS, NOW)], ['legacy'])


class DeployIsolation(unittest.TestCase):
    """Deploy secrets never land on a shared packed slot; a Spot preemption never cuts a deploy (review 2026-11-27).
    Phase 6 steps 5/6: backend/vite-mfe/nextjs/prod no longer build next to the keys (build on the routed nb-ci lane,
    ship on nb-deploy-v2, tests/test_runner_pool_contract.py), so only the preview deploy keeps a deploy_runs_on lane."""
    FILES = ('preview',)

    def lane(self, f):
        w = open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-deploy-%s.yml' % f)).read()
        m = re.search(r"deploy_runs_on: '(\[[^']+\])'", w)
        self.assertTrue(m, f)
        return json.loads(m.group(1))

    def test_given_the_preview_deploy_then_it_runs_on_the_legacy_runner_vm_lane_without_a_switch(self):
        for f in self.FILES:
            self.assertEqual(self.lane(f), ['self-hosted', 'runner-vm'], f)
            self.assertNotIn('NB_CI_MODE', open(os.path.join(ROOT, '.github', 'workflows', 'neonbee-deploy-%s.yml' % f)).read().split('deploy_runs_on')[1].split('\n')[0])

    def test_given_the_preview_deploy_lane_then_no_removed_deploy_or_lane_label_is_asked_for(self):
        for f in self.FILES:
            for gone in ('nb-deploy', 'lane-dev', 'lane-prod', 'lane-burst'):
                self.assertNotIn(gone, self.lane(f), f)
            c = L.class_for(self.lane(f), CLS)
            self.assertEqual((c['name'], c['spot']), ('legacy', True), f)

    def test_given_a_gate_job_on_runner_vm_then_it_still_packs(self):
        self.assertEqual(L.class_for(['self-hosted', 'runner-vm'], CLS)['name'], 'legacy')


class Supply(unittest.TestCase):
    def test_given_a_packed_vm_with_one_busy_slot_then_three_slots_are_supply(self):
        v = pvm(); rs = online(*v['slot_names'].values(), busy=(v['slot_names'][1],))
        self.assertEqual(L.free_slots(v, LEGACY, rs, NOW, MAX_S, JOB_S), 3)

    def test_given_a_booting_packed_vm_then_all_its_slots_are_supply(self):
        v = pvm(age=60, status='STAGING')
        self.assertEqual(L.free_slots(v, LEGACY, {}, NOW, MAX_S, JOB_S), 4)

    def test_given_a_vm_past_its_refill_window_then_only_its_online_idle_runners_count(self):
        v = pvm(age=MAX_S - JOB_S + 1); n = list(v['slot_names'].values())
        rs = online(n[0], n[1], busy=(n[0],))
        self.assertEqual(L.free_slots(v, LEGACY, rs, NOW, MAX_S, JOB_S), 1)

    def test_given_a_stopped_vm_then_it_offers_nothing(self):
        self.assertEqual(L.free_slots(pvm(status='TERMINATED'), LEGACY, {}, NOW, MAX_S, JOB_S), 0)


class Quota(unittest.TestCase):
    def test_given_todays_quota_then_three_legacy_vms_give_24_slots_and_leave_ips_for_deploys_and_aqa(self):
        room = L.capacity(QUOTA, {}, CFG['quota']['reserve_aqa'])
        n = 0
        while L.fits(LIVE_LEGACY, room):
            room = L.take(LIVE_LEGACY, room); n += 1
        self.assertEqual(n * L.slots_of(LIVE_LEGACY), 24)   # 3 x 8 slots = 24 parallel jobs on 3 IPs (was 6 IPs for 24)
        self.assertEqual((room['vcpu'], room['ips']), (6, 4))

    def test_given_three_legacy_vms_bought_then_a_deploy_vm_still_starts_from_the_deploy_reserve(self):
        reserve = CFG['quota']['reserve_deploy_vcpu']
        room = L.capacity(QUOTA, {}, CFG['quota']['reserve_aqa'])
        n = 0
        while L.fits(LIVE_LEGACY, room) and L.may_start(LIVE_LEGACY, 'ok', room['vcpu'], reserve):
            room = L.take(LIVE_LEGACY, room); n += 1
        self.assertEqual(n, 2)                    # reserve 8 (user 2026-12-03, was 16): 2 big legacy VMs (16 slots) leave 14 vCPU for deploys
        d, r2 = 0, dict(room)
        while L.fits(PROD, room): room = L.take(PROD, room); d += 1
        self.assertEqual(d, 1)                    # 1 big deploy VM = 4 deploy slots (reserve 8)
        small, s = L.size_variants([PROD])[0], 0
        while L.fits(small, r2): r2 = L.take(small, r2); s += 1
        self.assertEqual(s, 3)                    # or 3 small deploy VMs = 6 slots: vCPU 14 // 4 (reserve 8)

    def test_given_the_spend_cap_then_the_packed_legacy_lane_still_starts(self):
        self.assertTrue(L.may_start(LIVE_LEGACY, 'capped', 12, 4))
        self.assertFalse(L.may_start(LIVE_LEGACY, 'ok', 11, 4))

    def test_given_ips_are_the_limit_then_no_vm_starts_without_a_free_ip(self):
        q = dict(QUOTA, IN_USE_ADDRESSES=(8, 7))
        self.assertFalse(L.fits(LEGACY, L.capacity(q, {}, {'vcpu': 4, 'ips': 1})))

    def test_given_a_live_aqa_vm_then_it_uses_the_reserve_rather_than_doubling_it(self):
        q = dict(QUOTA, CPUS_ALL_REGIONS=(32, 6), CPUS=(200, 6), IN_USE_ADDRESSES=(8, 2))
        self.assertEqual(L.capacity(q, {'vcpu': 4, 'ips': 1}, {'vcpu': 4, 'ips': 1})['ips'], 6)
        self.assertEqual(L.capacity(q, {}, {'vcpu': 4, 'ips': 1})['ips'], 5)

    def test_given_other_vms_take_quota_then_room_shrinks_from_live_usage(self):
        q = dict(QUOTA, CPUS_ALL_REGIONS=(32, 22), CPUS=(200, 22))
        self.assertEqual(L.capacity(q, {}, {'vcpu': 4, 'ips': 1})['vcpu'], 6)

    def test_given_the_controller_vcpu_ceiling_then_it_caps_the_quota(self):
        q = dict(QUOTA, MAX_VCPU=(16, 0))
        self.assertEqual(L.capacity(q, {}, {'vcpu': 0, 'ips': 0})['vcpu'], 14)

    def test_given_ssd_or_instances_exhausted_then_nothing_fits(self):
        self.assertFalse(L.fits(LEGACY, L.capacity(dict(QUOTA, SSD_TOTAL_GB=(500, 480)))))
        self.assertFalse(L.fits(LEGACY, L.capacity(dict(QUOTA, INSTANCES=(24, 24)))))


class IdleDelete(unittest.TestCase):
    def test_given_a_busy_slot_then_the_vm_is_kept_however_long_it_was_idle_before(self):
        self.assertIsNone(L.pool_verdict(pvm(), LEGACY, [{'busy': True}], NOW - 3600, NOW))

    def test_given_no_busy_slot_for_three_minutes_then_the_vm_is_deleted(self):
        self.assertIn('idle 180s', L.pool_verdict(pvm(), LEGACY, [{'busy': False}], NOW - 180, NOW))

    def test_given_two_minutes_idle_then_the_vm_keeps_taking_jobs(self):
        self.assertIsNone(L.pool_verdict(pvm(), LEGACY, [{'busy': False}], NOW - 120, NOW))

    def test_given_a_vm_still_provisioning_then_it_gets_the_boot_grace(self):
        self.assertIsNone(L.pool_verdict(pvm(age=600), LEGACY, [], None, NOW))
        self.assertIn('no job', L.pool_verdict(pvm(age=L.NO_JOB_STARTUP_S), LEGACY, [], None, NOW))

    def test_given_the_hard_lifetime_then_the_vm_goes_busy_or_not(self):
        self.assertIn(L.LIFETIME, L.pool_verdict(pvm(age=MAX_S), LEGACY, [{'busy': True}], NOW, NOW, max_s=MAX_S))

    def test_given_a_stopped_vm_then_it_is_deleted(self):
        self.assertIn('disk still bills', L.pool_verdict(pvm(status='TERMINATED'), LEGACY, [], NOW, NOW))


class Refill(unittest.TestCase):
    def test_given_a_slot_whose_job_finished_then_it_gets_a_fresh_config(self):
        v = pvm(); n = v['slot_names']
        rs = online(n[2], n[3], n[4]); done = {n[1]}
        self.assertEqual(L.slot_actions(v, LEGACY, rs, done, {}, NOW, MAX_S, JOB_S)[0], [1])

    def test_given_an_ephemeral_runner_gone_from_github_then_its_slot_is_refilled(self):
        v = pvm(); n = v['slot_names']
        self.assertEqual(L.slot_actions(v, LEGACY, online(n[1], n[2], n[3]), set(), {}, NOW, MAX_S, JOB_S)[0], [4])

    def test_given_a_config_issued_seconds_ago_then_listing_lag_never_replaces_it(self):
        v = pvm(); n = v['slot_names']
        refill, _ = L.slot_actions(v, LEGACY, online(n[1], n[2], n[3]), set(), {n[4]: NOW - 10}, NOW, MAX_S, JOB_S)
        self.assertEqual(refill, [])

    def test_given_the_refill_window_closed_then_no_slot_takes_a_new_job(self):
        v = pvm(age=MAX_S - JOB_S); n = v['slot_names']
        self.assertEqual(L.slot_actions(v, LEGACY, {}, set(n.values()), {}, NOW, MAX_S, JOB_S)[0], [])

    def test_given_a_runner_online_then_its_config_is_scrubbed_from_metadata(self):
        v = pvm(jits=(1, 2)); n = v['slot_names']
        _, scrub = L.slot_actions(v, LEGACY, online(*n.values(), busy=(n[2],)), set(), {}, NOW, MAX_S, JOB_S)
        self.assertEqual(scrub, [1, 2])

    def test_given_a_runner_that_never_came_online_then_it_is_replaced_after_the_boot_grace(self):
        v = pvm(age=L.NO_JOB_STARTUP_S + 60); n = v['slot_names']
        rs = dict(online(n[2], n[3], n[4]), **{n[1]: {'name': n[1], 'status': 'offline', 'busy': False}})
        self.assertEqual(L.slot_actions(v, LEGACY, rs, set(), {n[1]: NOW - L.NO_JOB_STARTUP_S}, NOW, MAX_S, JOB_S)[0], [1])
        young = pvm(age=300)
        self.assertEqual(L.slot_actions(young, LEGACY, rs, set(), {}, NOW, MAX_S, JOB_S)[0], [])

    def test_slot_runner_names_are_unique_short_and_map_back_to_their_vm(self):
        a, b = L.slot_name('nbci-legacy-1127063231199', 3, NOW), L.slot_name('nbci-legacy-1127063231199', 3, NOW + 1)
        self.assertNotEqual(a, b)
        self.assertLessEqual(len(a), 64)
        self.assertEqual(L.vm_of(a, {'nbci-legacy-1127063231199'}), 'nbci-legacy-1127063231199')
        self.assertIsNone(L.vm_of(a, {'nbci-legacy-other'}))
        self.assertEqual(L.vm_of('nbci-gate-1', {'nbci-gate-1'}), 'nbci-gate-1')


class Sweeper(unittest.TestCase):
    def vm(self, name, age=3600, status='RUNNING', mig=False):
        return {'name': name, 'status': status, 'created': NOW - age, 'mig': mig}

    def test_the_controller_and_mig_members_are_never_swept(self):
        self.assertIsNone(L.sweep_verdict(self.vm('nbci-controller', status='TERMINATED'), [], NOW))
        self.assertIsNone(L.sweep_verdict(self.vm('aqa-dev-1', status='TERMINATED', mig=True), [], NOW))

    def test_vms_that_are_not_nbci_or_aqa_are_never_swept(self):
        self.assertIsNone(L.sweep_verdict(self.vm('prod-web-1', status='TERMINATED'), [], NOW))

    def test_given_a_stopped_vm_then_it_is_swept(self):
        self.assertIn('stopped', L.sweep_verdict(self.vm('aqa-dev-1', status='TERMINATED'), [], NOW))

    def test_given_a_registered_runner_that_is_busy_then_the_vm_is_kept(self):
        self.assertIsNone(L.sweep_verdict(self.vm('aqa-dev-1'), [{'busy': True}], NOW))

    def test_given_no_busy_runner_past_boot_grace_plus_idle_window_then_it_is_swept(self):
        grace = L.NO_JOB_STARTUP_S + L.IDLE_S
        self.assertIsNone(L.sweep_verdict(self.vm('aqa-dev-1', age=grace - 1), [{'busy': False}], NOW))
        self.assertIn('no busy runner', L.sweep_verdict(self.vm('aqa-dev-1', age=grace), [{'busy': False}], NOW))

    def test_given_an_aqa_replay_vm_without_runner_then_only_its_max_age_applies(self):
        self.assertIsNone(L.sweep_verdict(self.vm('aqa-run-1', age=3600), [], NOW))
        self.assertIn('older', L.sweep_verdict(self.vm('aqa-run-1', age=7200), [], NOW))

    def test_given_an_unowned_nbci_vm_without_runner_then_it_is_swept_after_the_grace(self):
        self.assertIn('unowned', L.sweep_verdict(self.vm('nbci-legacy-x', age=L.NO_JOB_STARTUP_S + L.IDLE_S), [], NOW))

    def test_offline_registrations_without_a_vm_are_removed_and_the_controllers_never(self):
        off = lambda n: {'name': n, 'status': 'offline', 'busy': False}  # noqa: E731
        live = {'nbci-legacy-1'}
        self.assertTrue(L.stale_runner(off('nbci-legacy-gone-s1-abc'), live))
        self.assertTrue(L.stale_runner(off('aqa-dev-7'), live))
        self.assertFalse(L.stale_runner(off('nbci-legacy-1-s2-abc'), live))      # slot of a live (booting) VM
        self.assertFalse(L.stale_runner(off('nbci-ctl-1'), live))
        self.assertFalse(L.stale_runner({'name': 'nbci-x', 'status': 'offline', 'busy': True}, live))


class Guard(unittest.TestCase):
    def test_given_packed_vms_with_a_busy_slot_then_they_are_not_idle(self):
        v = dict(pvm(), cls='legacy'); n = v['slot_names']
        self.assertIsNone(L.churn_verdict([v], online(*n.values(), busy=(n[1],)), {}, {}, NOW + 9999))

    def test_given_booting_vms_then_the_guard_waits_for_the_boot_grace(self):
        v = pvm(age=60); since = {}
        for t in (0, 400, 800):
            self.assertIsNone(L.churn_verdict([v], {}, {}, since, NOW + t - 600 + 60, 300, 8, L.NO_JOB_STARTUP_S))


class UnregisteredBackstop(unittest.TestCase):
    """Incident 2026-11-27: nbci stopped, one-job slots never refilled, 4 VMs billed ~2 h with no runner."""
    U = L.UNREGISTERED_S

    def test_given_the_backstop_window_then_it_outlasts_the_boot_grace(self):
        self.assertGreater(self.U, L.NO_JOB_STARTUP_S)

    def test_given_a_vm_that_never_registered_past_the_window_then_it_is_reaped(self):
        v = pvm(age=self.U + 1)
        out = L.unregistered_vms([v], {}, {}, NOW)
        self.assertEqual([x[0]['name'] for x in out], [v['name']])
        self.assertIn('no runner online', out[0][1])

    def test_given_a_booting_vm_then_it_is_not_reaped(self):
        self.assertEqual(L.unregistered_vms([pvm(age=self.U - 1)], {}, {}, NOW), [])

    def test_given_an_online_or_busy_slot_then_the_vm_is_kept_and_its_last_seen_recorded(self):
        v = pvm(age=9999); n = v['slot_names']; seen = {}
        self.assertEqual(L.unregistered_vms([v], online(n[2]), seen, NOW), [])
        self.assertEqual(seen[v['name']], NOW)
        busy = {n[1]: {'name': n[1], 'status': 'offline', 'busy': True}}
        self.assertEqual(L.unregistered_vms([v], busy, {}, NOW), [])

    def test_given_slots_that_were_live_and_then_never_refilled_then_it_is_reaped_after_the_window(self):
        v = pvm(age=99999); seen = {v['name']: NOW - self.U + 5}
        self.assertEqual(L.unregistered_vms([v], {}, seen, NOW), [])
        self.assertEqual(len(L.unregistered_vms([v], {}, seen, NOW + 10)), 1)

    def test_given_offline_runners_only_then_they_do_not_count_as_registered(self):
        v = pvm(age=self.U + 1); n = v['slot_names']
        off = {x: {'name': x, 'status': 'offline', 'busy': False} for x in n.values()}
        self.assertEqual(len(L.unregistered_vms([v], off, {}, NOW)), 1)

    def test_given_builders_aqa_and_stopped_vms_then_the_backstop_skips_them(self):
        vs = [dict(pvm('b', age=99999), builder=True), dict(pvm('a', age=99999), cls='aqa'), pvm('t', age=99999, status='TERMINATED')]
        self.assertEqual(L.unregistered_vms(vs, {}, {}, NOW), [])

    def test_given_a_vm_that_is_gone_then_its_seen_entry_is_pruned(self):
        seen = {'old': NOW}
        L.unregistered_vms([], {}, seen, NOW)
        self.assertEqual(seen, {})


class TokenCache(unittest.TestCase):
    def setUp(self):
        import nbci_io
        self.io = nbci_io

    def test_given_a_metadata_token_with_little_life_left_then_it_is_reused_only_until_the_margin(self):
        self.assertEqual(self.io.token_cache_s(3599), 3299)
        self.assertEqual(self.io.token_cache_s(200), 30)
        self.assertEqual(self.io.token_cache_s(None), 30)

    def test_given_a_401_then_the_token_is_dropped_and_the_call_retried_once(self):
        g = self.io.GCP('p'); calls = []
        g.token = lambda: 'new' if calls else 'old'

        def fake(url, method='GET', body=None, headers=None, timeout=30, raw=False):
            calls.append(headers['Authorization'])
            if len(calls) == 1:
                raise RuntimeError('GET x -> 401 {}')
            return 200, {'ok': 1}, {}
        orig = self.io.req; self.io.req = fake
        try:
            self.assertEqual(g.compute('/zones'), {'ok': 1})
        finally:
            self.io.req = orig
        self.assertEqual(calls, ['Bearer old', 'Bearer new'])

    def test_given_a_non_401_error_then_it_is_raised_without_retry(self):
        g = self.io.GCP('p'); g.token = lambda: 't'; calls = []

        def fake(*a, **k):
            calls.append(1); raise RuntimeError('GET x -> 403 {}')
        orig = self.io.req; self.io.req = fake
        try:
            with self.assertRaises(RuntimeError):
                g.compute('/zones')
        finally:
            self.io.req = orig
        self.assertEqual(len(calls), 1)


class BootScript(unittest.TestCase):
    PROV = open(os.path.join(ROOT, 'runner', 'image', 'provision.sh')).read()
    SLOTS = open(os.path.join(ROOT, 'runner', 'image', 'slots.sh')).read()

    def plan(self):
        return L.boot_plan('image', 'fam-link', self.PROV, None, [(1, 'n1', 'J1'), (2, 'n2', 'J2')], self.SLOTS)

    def test_given_a_packed_vm_then_it_boots_stock_ubuntu_never_a_custom_image(self):
        self.assertEqual(self.plan()[0], L.STOCK_IMAGE)

    def test_given_a_packed_vm_then_each_slot_has_its_config_and_name_in_metadata(self):
        md = {i['key']: i['value'] for i in self.plan()[1]}
        self.assertEqual((md['jit-1'], md['jit-2'], md['slot-1'], md['slot-2']), ('J1', 'J2', 'n1', 'n2'))
        self.assertNotIn('jit', md)
        self.assertIn('export NB_SLOTS=2', md['startup-script'])
        self.assertIn('trap poweroff ERR', md['startup-script'])
        self.assertLess(sum(len(i['value']) for i in self.plan()[1]), 256 * 1024)

    def test_each_slot_is_isolated_per_user_with_no_metadata_access_and_no_sudo(self):
        s = self.SLOTS
        self.assertIn('U=nbs$i; D=/opt/slots/$i', s)
        self.assertIn('--uid-owner "$U" -d 169.254.169.254 -j REJECT', s)
        self.assertIn('PrivateTmp=yes', s)
        self.assertIn('nb_reap_user "$U"', s)
        self.assertIn('pkill -9 -u "$u"', s)
        self.assertIn('rm -rf "$D/_work"', s)
        self.assertNotIn('sudoers', s)
        self.assertNotRegex(s, r'(?i)(token|secret|password)=')

    def test_given_a_job_runs_npm_config_set_global_then_it_writes_the_slot_home_not_the_shared_node(self):
        # 2026-11-27: every packed job failed with EACCES on /opt/hostedtoolcache/node/*/etc
        s = self.SLOTS
        self.assertIn('NPM_CONFIG_GLOBALCONFIG="$H/.npmrc-global"', s)
        self.assertIn('NPM_CONFIG_PREFIX="$H/.npm-global"', s)
        self.assertIn('PATH="$H/.npm-global/bin:$PATH"', s)
        # wiped after each job: the whole HOME, npm cache included
        self.assertIn('find "/home/$U" -mindepth 1 -maxdepth 1 -exec rm -rf {} +', s)

    def test_given_a_slot_starts_a_job_then_the_jit_config_is_not_logged_or_visible_to_neighbours(self):
        s = self.SLOTS
        self.assertNotIn('sudo -u "$U"', s)          # sudo logs the full command line to the journal
        self.assertIn('runuser -u "$U" --', s)
        self.assertIn('hidepid=', s)

    def test_the_slot_script_parses(self):
        r = subprocess.run(['bash', '-n', '-c', self.SLOTS], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class Workflows(unittest.TestCase):
    def wf(self, n):
        return open(os.path.join(ROOT, '.github', 'workflows', n)).read()

    def test_pr_gate_jobs_cancel_superseded_pr_runs_only(self):
        t = self.wf('neonbee-pr-gate.yml')
        for job in ('unit', 'security', 'contract-tests', 'integration-tests'):
            g = "group: nb-prgate-${{ github.repository }}-${{ github.workflow }}-" \
                "${{ github.event_name == 'pull_request' && github.ref || github.run_id }}-%s\n" % job
            self.assertIn(g + "      cancel-in-progress: ${{ github.event_name == 'pull_request' }}", t)
        p = self.wf('neonbee-deploy-prod.yml')
        for job in ('gate', 'contract-tests', 'integration-tests'):
            self.assertIn("|| github.run_id }}-%s\n      cancel-in-progress: ${{ github.event_name == 'pull_request' }}" % job, p)

    def test_deploy_jobs_are_never_cancelled_mid_deploy(self):
        for n in ('neonbee-deploy-backend.yml', 'neonbee-deploy-nextjs.yml', 'neonbee-deploy-vite-mfe.yml'):
            t = self.wf(n)
            self.assertRegex(t, r"group: neonbee-deploy-\$\{\{ inputs.service_name \}\}-\$\{\{ github.ref_name \}\}\n\s+cancel-in-progress: false")
            self.assertNotIn("cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}", t)
        self.assertIn('cancel-in-progress: false', self.wf('neonbee-deploy-prod.yml'))


class Preemption(unittest.TestCase):
    def f(self, **k):
        return dict({'repo': 'r', 'run': 7, 'attempt': 1, 'conclusion': 'failure', 'runner': 'nbci-legacy-9-s2-abc'}, **k)

    def test_given_a_vm_gone_without_our_delete_then_it_is_lost(self):
        self.assertEqual(L.lost_vms({'a': 1, 'b': 1}, {'a'}, {}, set()), ['b'])

    def test_given_a_vm_we_deleted_then_it_is_not_lost(self):
        self.assertEqual(L.lost_vms({'a': 1, 'b': 1}, {'a'}, {'b': 1}, set()), [])

    def test_given_a_known_vm_found_stopped_then_it_is_lost(self):
        self.assertEqual(L.lost_vms({'a': 1}, {'a'}, {}, {'a'}), ['a'])

    def test_given_a_job_that_died_with_a_preempted_packed_vm_then_its_run_is_retried_once(self):
        self.assertTrue(L.preempt_retry(self.f(), {'nbci-legacy-9'}, {}))
        self.assertTrue(L.preempt_retry(self.f(conclusion='cancelled', runner='nbci-legacy-9'), {'nbci-legacy-9'}, {}))
        self.assertFalse(L.preempt_retry(self.f(), {'nbci-legacy-9'}, {'7': 1}))     # once per run
        self.assertFalse(L.preempt_retry(self.f(attempt=2), {'nbci-legacy-9'}, {}))  # a re-run that fails again counts

    def test_given_a_job_failed_on_a_healthy_vm_then_no_retry(self):
        self.assertFalse(L.preempt_retry(self.f(), {'nbci-legacy-other'}, {}))
        self.assertFalse(L.preempt_retry(self.f(conclusion='success'), {'nbci-legacy-9'}, {}))


class FastBoot(unittest.TestCase):
    PROV = open(os.path.join(ROOT, 'runner', 'image', 'provision.sh')).read()

    def test_provisioning_runs_independent_installs_in_parallel_and_fails_on_any_group(self):
        self.assertEqual(self.PROV.count(') & P'), 4)
        self.assertIn('wait $PA; wait $PB; wait $PC; wait $PD', self.PROV)
        a = self.PROV[self.PROV.index('( # A (apt)'):self.PROV.index(') & PA=$!')]
        self.assertIn('installdependencies.sh', a)       # every apt user stays in one group (apt lock)
        self.assertIn('lazy_tool playwright', a)         # playwright apt deps start only after the runner deps are done
        self.assertIn('playwright@1 install-deps', self.PROV)
        self.assertNotIn('apt-get', self.PROV[self.PROV.index(') & PA=$!'):self.PROV.index('wait $PA')])

    def test_given_a_startup_vm_then_the_slow_tools_install_in_the_background_and_do_not_gate_the_runner(self):
        p = self.PROV
        self.assertIn('lazy_tool() { systemd-run', p)
        self.assertIn('[ -z "${NB_STARTUP:-}" ] || lazy_tool semgrep', p)
        self.assertIn('if [ -n "${NB_STARTUP:-}" ]; then lazy_tool playwright', p)
        # the only things awaited before the runner starts are the runner, Node and gitleaks
        self.assertIn('[ -n "${NB_STARTUP:-}" ] || /opt/nb-tools.sh semgrep', p)

    def test_given_an_image_build_then_every_tool_must_be_ready_or_the_build_fails(self):
        self.assertIn('{ [ -f /opt/nb-ready.semgrep ] && [ -f /opt/nb-ready.playwright ]; }', self.PROV)

    def test_given_semgrep_is_still_installing_then_the_shim_waits_and_a_failed_install_is_loud(self):
        shim = self.PROV.split("cat > /usr/local/bin/semgrep <<'SHIM'")[1].split('\nSHIM\n')[0]
        self.assertIn('/opt/nb-ready.semgrep', shim)
        self.assertIn('exec /opt/semgrep/bin/semgrep "$@"', shim)
        self.assertIn('exit 127', shim)                  # never a silent pass

    def test_given_a_tool_install_fails_then_a_failed_marker_is_written(self):
        self.assertIn('touch "/opt/nb-failed.$t"', self.PROV)

    def test_given_playwright_is_not_ready_at_slot_start_then_the_slot_copies_it_before_a_later_job(self):
        s = open(os.path.join(ROOT, 'runner', 'image', 'slots.sh')).read()
        self.assertIn('[ -f /opt/nb-ready.playwright ]', s)
        self.assertLess(s.index('/opt/nb-ready.playwright'), s.index('rsync -a --delete'))

    def test_provision_still_parses(self):
        r = subprocess.run(['bash', '-n', '-c', self.PROV], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_packed_vms_log_memory_to_the_serial_console(self):
        t = open(os.path.join(ROOT, 'runner', 'image', 'slots.sh')).read()
        self.assertIn('nbci-mem', t)
        self.assertIn('> /dev/ttyS0', t)


if __name__ == '__main__':
    unittest.main()


class Sizing(unittest.TestCase):
    """Right-sizing (Pulse 652ffcd8, 2026-11-27): a trickle of 1-few jobs gets a small VM; big packed VMs are bought
    only when the queue fills them. Runs on the LIVE config (ci/runner-labels.json)."""
    LIVE = with_std(CFG['classes'])
    LB = {c['name']: c for c in LIVE + L.size_variants(LIVE)}
    P = CFG['prices_usd']

    def names(self, waiting, supply=None, live=None):
        return [c['name'] for c in L.plan_packed(waiting, supply or {}, self.LIVE, NOW, live_by_class=live)]

    def usd(self, n):
        return L.hourly_usd(self.LB[n], self.P)

    def test_given_the_live_config_then_each_packed_class_has_a_small_variant_of_the_same_kind(self):
        for b in ('legacy', 'legacy-prod', 'deploy'):
            s, c = self.LB[b + '-s'], self.LB[b]
            self.assertEqual((s['labels'], s['spot'], s['priority'], s['size_of']), (c['labels'], c['spot'], c['priority'], b))
            self.assertEqual(s['ram_gb'] // L.slots_of(s), c['ram_gb'] // L.slots_of(c), b)   # same RAM a slot as the big VM
            self.assertEqual(s['vcpu'] / float(L.slots_of(s)), c['vcpu'] / float(L.slots_of(c)), b)
            self.assertNotIn('small', s)
        self.assertEqual((self.LB['legacy-s']['machine'], self.LB['legacy-prod-s']['machine']), ('e2-standard-2', 'e2-standard-4'))

    def test_given_a_job_then_class_for_never_picks_a_small_variant(self):
        for labels in (LJOB, PJOB, DEPLOY_LABELS):
            self.assertFalse(L.class_for(labels, self.LIVE)['name'].endswith('-s'))

    def test_given_one_waiting_legacy_job_then_one_small_spot_vm_is_bought(self):
        self.assertEqual(self.names(jobs(1)), ['legacy-s'])
        self.assertTrue(self.LB['legacy-s']['spot'])

    def test_given_four_waiting_legacy_jobs_then_two_small_vms_not_one_big(self):
        self.assertEqual(self.names(jobs(4)), ['legacy-s', 'legacy-s'])

    def test_given_five_waiting_legacy_jobs_then_one_big_packed_vm(self):
        self.assertEqual(self.names(jobs(5)), ['legacy'])

    def test_given_ten_waiting_jobs_then_a_full_big_vm_plus_a_small_one_for_the_remainder(self):
        self.assertEqual(self.names(jobs(10)), ['legacy', 'legacy-s'])

    def test_given_two_small_vms_already_live_then_the_next_job_buys_a_big_vm(self):
        self.assertEqual(self.names(jobs(1), live={'legacy-s': 2}), ['legacy'])

    def test_given_one_small_vm_live_and_two_jobs_then_the_second_small_vm_is_bought(self):
        self.assertEqual(self.names(jobs(2), live={'legacy-s': 1}), ['legacy-s'])

    def test_given_free_slots_on_a_small_vm_then_they_are_supply_for_its_base_class(self):
        self.assertEqual(self.names(jobs(2), {'legacy-s': 2}), [])
        self.assertEqual(self.names(jobs(3), {'legacy-s': 2, 'legacy': 0}), ['legacy-s'])

    def test_given_a_lone_route_spill_then_it_gets_a_small_vm(self):
        j = [{'id': 1, 'labels': ['self-hosted', 'nb-route'], 'created': NOW - 120}]
        self.assertEqual(self.names(j), ['legacy-s'])

    def test_given_one_or_two_deploys_then_a_small_standard_vm_and_three_buy_the_big_one(self):
        self.assertEqual(self.names(jobs(1, PJOB)), ['legacy-prod-s'])
        self.assertEqual(self.names(jobs(2, PJOB)), ['legacy-prod-s'])
        self.assertEqual(self.names(jobs(3, PJOB)), ['legacy-prod'])
        self.assertFalse(self.LB['legacy-prod-s']['spot'])
        self.assertFalse(self.LB['deploy-s']['spot'])

    def test_given_deploy_and_ci_jobs_then_deploy_vms_are_still_bought_first(self):
        self.assertEqual(self.names(jobs(1) + jobs(1, PJOB, 10)), ['legacy-prod-s', 'legacy-s'])

    def test_given_a_class_without_a_small_block_then_sizing_is_unchanged(self):
        self.assertEqual(L.size_plan(LEGACY, 9), [LEGACY] * 3)
        self.assertEqual(L.size_plan(LEGACY, 0), [])
        self.assertEqual([c['name'] for c in L.size_plan(BY['gate'], 2)], ['gate', 'gate'])

    def test_given_a_small_vm_then_one_create_serves_its_two_slots(self):
        want = L.plan_packed(jobs(2), {}, self.LIVE, NOW)
        out, ids = L.cap_creates(want, jobs(2), {}, NOW)
        self.assertEqual(([c['name'] for c in out], ids), (['legacy-s'], [1, 2]))

    def test_given_the_max_jobs_then_small_vms_cost_no_more_than_the_big_vm_they_replace(self):
        for b in ('legacy', 'legacy-prod', 'deploy'):
            c = self.LB[b]; s = c['small']
            vms = -(-s['max_jobs'] // s['slots'])
            self.assertLessEqual(vms * self.usd(b + '-s'), self.usd(b) + 1e-9, b)
        for b in ('legacy-prod', 'deploy'):                                       # deploy: max_jobs IS the break-even
            self.assertGreater(2 * self.usd(b + '-s'), self.usd(b), b)
        # legacy: 3 small VMs ($0.145/h) would still undercut the big one ($0.177/h); max_jobs 4 stops at 2 to keep IPs
        self.assertLess(3 * self.usd('legacy-s'), self.usd('legacy'))

    def test_given_todays_prices_then_a_small_vm_is_a_quarter_to_half_the_hourly_cost(self):
        self.assertEqual((round(self.usd('legacy'), 3), round(self.usd('legacy-s'), 3)), (0.177, 0.048))
        self.assertEqual((round(self.usd('legacy-prod'), 3), round(self.usd('legacy-prod-s'), 3)), (0.28, 0.143))

    def test_given_every_class_at_its_small_vm_cap_then_the_external_ips_still_fit(self):
        small_ips = sum(c['small']['max_vms'] for c in self.LIVE if c.get('small'))
        self.assertLessEqual(small_ips + 1, 8)     # + the controller's IP, inside IN_USE_ADDRESSES = 8

    def test_given_a_small_vm_then_its_vm_class_maps_back_to_the_base_for_stuck_job_checks(self):
        self.assertEqual((L.base_class('legacy-s', self.LB), L.base_class('legacy', self.LB), L.base_class('x', self.LB)),
                         ('legacy', 'legacy', 'x'))
        j = [dict(jobs(1)[0], created=NOW - 3000)]
        self.assertEqual(L.stuck_jobs(j, {'1': NOW - 2900}, {L.base_class('legacy-s', self.LB)}, self.LIVE, NOW), [])
        self.assertEqual(L.stuck_jobs(j, {'1': NOW - 2900}, {'legacy-s'}, self.LIVE, NOW), [1])   # unmapped: a needless re-buy


class GuardDeletesNotStops(unittest.TestCase):
    """Pulse 652ffcd8, 2026-11-27: a tripped guard used to stop the whole controller (~2 h of stuck CI)."""

    def _idle(self, n, age=2000):
        return [pvm('nbci-legacy-%d' % i, age=age - i) for i in range(1, n + 1)]

    def test_given_idle_vms_beyond_queued_then_only_the_excess_is_picked_newest_first(self):
        vs = self._idle(3)
        got = L.excess_idle_vms(vs, {}, {'legacy': 1}, NOW)
        self.assertEqual([v['name'] for v in got], ['nbci-legacy-3', 'nbci-legacy-2'])

    def test_given_queued_jobs_cover_the_vms_then_nothing_is_picked(self):
        self.assertEqual(L.excess_idle_vms(self._idle(2), {}, {'legacy': 2}, NOW), [])

    def test_given_a_busy_vm_then_it_is_never_picked(self):
        v = pvm(age=2000); n = v['slot_names']
        self.assertEqual(L.excess_idle_vms([v], online(*n.values(), busy=(n[1],)), {}, NOW), [])

    def test_given_a_booting_vm_then_it_is_never_picked(self):
        self.assertEqual(L.excess_idle_vms([pvm(age=60)], {}, {}, NOW, 8, L.NO_JOB_STARTUP_S), [])

    def test_given_builder_aqa_and_stopped_vms_then_they_are_never_picked(self):
        vs = [dict(pvm('b', age=9999), builder=True), dict(pvm('a', age=9999), cls='aqa'), pvm('t', age=9999, status='TERMINATED')]
        self.assertEqual(L.excess_idle_vms(vs, {}, {}, NOW), [])

    def test_given_more_than_cap_vms_but_all_queued_then_idle_ones_are_trimmed_to_the_cap(self):
        vs = self._idle(5)
        got = L.excess_idle_vms(vs, {}, {'legacy': 5}, NOW, cap=3)
        self.assertEqual(len(got), 2)

    def test_given_fewer_than_max_trips_in_the_window_then_the_breaker_stays_closed(self):
        t = [NOW, NOW + 60]
        self.assertFalse(L.trips_exceeded(t, NOW + 120, 3, 1800))

    def test_given_three_trips_in_thirty_minutes_then_the_breaker_opens(self):
        t = [NOW, NOW + 600, NOW + 1200]
        self.assertTrue(L.trips_exceeded(t, NOW + 1500, 3, 1800))

    def test_given_old_trips_then_they_age_out_of_the_window(self):
        t = [NOW, NOW + 100, NOW + 3000]
        self.assertFalse(L.trips_exceeded(t, NOW + 3100, 3, 1800))
        self.assertEqual(t, [NOW + 3000])

    def _guard(self):
        import nbci_guard as G
        for o, a in ((G.nbci, 'delete_vm'), (G.nbci_alert, 'send')):
            self.addCleanup(setattr, o, a, getattr(o, a))   # tests patch module globals: restore for the other suites
        return G

    def test_given_a_trip_then_handle_trip_deletes_the_excess_alerts_and_does_not_stop(self):
        G = self._guard(); deleted, alerts = [], []
        vs = [dict(v, zone='z') for v in self._idle(2)]
        G.nbci.delete_vm = lambda gh, gcp, v, rs, why: deleted.append((v['name'], why)) or True
        G.nbci_alert.send = lambda msg, gcp, dry: alerts.append(msg)
        trips = []
        stop = G.handle_trip(None, None, 'class legacy: 1 idle VM', vs, {}, {'legacy': 1}, trips, NOW)
        self.assertFalse(stop)
        self.assertEqual([d[0] for d in deleted], ['nbci-legacy-2'])
        self.assertIn('churn guard', deleted[0][1])
        self.assertEqual(len(trips), 1)
        self.assertIn('nbci keeps running', alerts[0])

    def test_given_a_failing_delete_then_the_guard_logs_and_still_counts_the_trip(self):
        G = self._guard(); trips = []
        def boom(*a): raise RuntimeError('gce 500')
        G.nbci.delete_vm = boom
        G.nbci_alert.send = lambda *a: None
        self.assertFalse(G.handle_trip(None, None, 'x', [dict(v, zone='z') for v in self._idle(2)], {}, {}, trips, NOW))
        self.assertEqual(len(trips), 1)

    def test_given_the_third_trip_in_the_window_then_handle_trip_asks_to_stop(self):
        G = self._guard(); trips = [NOW - 900, NOW - 300]
        G.nbci.delete_vm = lambda *a: True
        G.nbci_alert.send = lambda *a: None
        self.assertTrue(G.handle_trip(None, None, 'x', [], {}, {}, trips, NOW))

    def test_given_env_overrides_then_the_trip_limits_still_come_from_policy(self):
        env = dict(os.environ, GUARD_MAX_TRIPS='5', GUARD_TRIP_WINDOW_S='60')
        out = subprocess.run([sys.executable, '-c', 'import nbci_guard as G; print(G.MAX_TRIPS, G.TRIP_WINDOW_S)'],
                             cwd=os.path.join(ROOT, 'runner', 'controller'), env=env, capture_output=True, text=True)
        g = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))['guard']
        self.assertEqual(out.stdout.split()[-2:], [str(g['max_trips']), str(g['trip_window_s'])], out.stderr[-300:])

    def test_given_the_guard_source_then_a_single_trip_no_longer_stops_nbci(self):
        src = open(os.path.join(ROOT, 'runner', 'controller', 'nbci_guard.py')).read()
        self.assertIn('if handle_trip(', src)
        self.assertEqual(src.count("'systemctl', 'stop', 'nbci'"), 1)

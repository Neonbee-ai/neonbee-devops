"""BDD tests for Phase 5 central deploy: push -> repository_dispatch plan, pilot gating, dedupe, artifact layout. No network."""
import copy, json, os, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_deploy as D  # noqa: E402

POLICY = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
SHA = 'a' * 40
FE, BE = 'so360-help-fe', 'so360-maintenance-be'
NOT = 'so360-shell-fe'   # shell host: not modelled by the central deploy, never in central_pilot


def push(repo=BE, ref='refs/heads/develop', after=SHA, **kw):
    return dict({'_repo': repo, 'ref': ref, 'after': after}, **kw)


BATCH2 = ('so360-sign-be', 'so360-insight-be', 'so360-platform-help-be', 'so360-platform-help-fe',
          'so360-insight-fe', 'so360-signal-fe', 'so360-timesheet-fe')   # batch 2: passed the full central dry-run on develop
BATCH5 = ('so360-chat-be', 'so360-chat-fe', 'so360-accounting-fe', 'so360-client-portal-pwa')   # batch 5: passed the full central dry-run on develop 2026-12-05, live on Dev only
BATCH6 = ('so360-connect-fe', 'so360-crm-fe', 'so360-dailystore-admin-fe', 'so360-documents-be')   # batch 6: passed the full central dry-run on develop 2026-12-05, live on Dev only
BATCH7 = ('so360-accounting-be', 'so360-contentforge-be', 'so360-documents-fe', 'so360-flow-be', 'so360-flow-fe', 'so360-folio-be', 'so360-folio-fe', 'so360-forms-fe')   # batch 7: passed the full central dry-run on develop 2026-12-05, live on Dev only
BATCH8 = ('so360-projects-fe', 'so360-maintenance-fe', 'so360-manufacturing-fe', 'so360-support-fe', 'so360-sign-fe')   # batch 8 (Phase 4 batch 1, 2026-12-10): batch-4 dry-run pilots, vite MFEs, values match the old develop callers; live on Dev only
BATCH9 = ('so360-fulfillment-fe', 'so360-inbox-fe', 'so360-inventory-fe', 'so360-neura-fe', 'so360-people-connect-fe')   # batch 9 (Phase 4 batch 2, 2026-12-11): batch-4 dry-run pilots, vite MFEs, values match the old develop callers; live on Dev only
BATCH10 = ('so360-marketing-fe', 'so360-sign-public-fe', 'so360-timesheet-be', 'so360-people-connect-be')   # batch 10 (Phase 4 batch 3, 2026-12-11): batch-4 dry-run pilots, 2 vite FEs + 2 single-instance backends, values match the old develop callers; live on Dev only
BATCH11 = ('so360-inventory-be', 'so360-manufacturing-be', 'so360-marketing-be', 'so360-neura-be', 'so360-projects-be', 'so360-signal-be', 'so360-subscription-be', 'so360-support-be', 'so360-lumen-be')   # batch 11 (Phase 4 batch 4, 2026-12-11): batch-3/4 dry-run pilots, 9 single-instance backends, values match the old develop callers; live on Dev only
BATCH12 = ('so360-sso-fe',)   # batch 12 (Phase 4 last repo, 2026-12-11): batch-4 dry-run pilot, vite FE (no shell packages), live on Dev
RETIRED = ('so360-mobility-be', 'so360-mobility-pwa')   # Mobility module retired 2026-12-05: removed from central deploy completely
LIVE = tuple(POLICY['deploy']['live_repos'])  # read from policy (no hard-coded count): the only repos live on Dev (develop); everything else, and every repo on main/qa, stays dry-run
# The remaining deployable repos added to central_planned (dry-run only) -> the kind their old caller maps onto
REMAINING = {'so360-shell-fe': 'vite-shell', 'so360-storefront-api': 'backend', 'so360-command-be': 'backend',
             'so360-storefront-web-fe': 'nextjs', 'so360-command': 'nextjs',
             'so360-partner-portal-fe': 'nextjs', 'so360-tools-fe': 'nextjs'}
# Deployable repos that fit no central kind yet: kept out of the policy until designed
NEEDS_DESIGN = ('neonbee-website', 'so360-coverage', 'so360-crew-mobile')


def pol(**d):
    p = copy.deepcopy(POLICY)
    # baseline = nothing live and no old-deploy declaration, so each test states exactly what it turns on
    p['deploy'].update({'mode': 'dry-run', 'live_repos': []})
    for svc in p['deploy']['services'].values():
        svc.pop('old_deploy_disabled', None)
    p['deploy'].update(d)
    return p


class Dispatch(unittest.TestCase):
    def test_given_a_pilot_push_to_develop_then_a_plan_is_made(self):
        self.assertEqual(D.plan(push(), POLICY), {'repo': BE, 'sha': SHA, 'branch': 'develop', 'mode': 'live'})

    def test_given_the_repo_is_not_in_the_pilot_then_no_plan(self):
        self.assertIsNone(D.plan(push(repo=NOT), POLICY))

    def test_given_a_feature_branch_push_then_no_plan(self):
        self.assertIsNone(D.plan(push(ref='refs/heads/feat/x'), POLICY))

    def test_given_a_tag_push_then_no_plan(self):
        self.assertIsNone(D.plan(push(ref='refs/tags/v1'), POLICY))

    def test_given_a_branch_delete_then_no_plan(self):
        self.assertIsNone(D.plan(push(after=D.ZERO, deleted=True), POLICY))

    def test_given_the_repo_name_only_in_the_payload_then_it_is_used(self):
        pl = D.plan({'ref': 'refs/heads/main', 'after': SHA, 'repository': {'name': FE}}, POLICY)
        self.assertEqual((pl['repo'], pl['branch']), (FE, 'main'))

    def test_given_a_plan_then_a_repository_dispatch_carries_the_three_values_in_client_payload(self):
        path, body = D.dispatch_request(D.plan(push(), POLICY), POLICY)
        self.assertEqual(path, 'repos/Neonbee-ai/neonbee-devops/dispatches')
        self.assertEqual(body, {'event_type': 'nb-deploy', 'client_payload': {'repo': BE, 'sha': SHA, 'branch': 'develop'}})

    def test_given_a_repository_dispatch_then_only_the_nbci_app_actor_is_accepted(self):
        self.assertTrue(D.actor_ok('nb-ci[bot]', POLICY))
        for bad in ('mallory', '', None, 'nb-ci', 'NB-CI[bot]'):
            self.assertFalse(D.actor_ok(bad, POLICY), bad)

    def test_given_the_cli_then_check_actor_exits_1_for_a_stranger_and_0_for_the_app(self):
        import subprocess
        cli = lambda who: subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'check-actor', who], capture_output=True).returncode
        self.assertEqual((cli('nb-ci[bot]'), cli('mallory')), (0, 1))

    def test_given_the_workflow_then_the_route_job_checks_the_trigger_for_repository_dispatch_only_before_validating(self):
        import yaml
        steps = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))['jobs']['route']['steps']
        i = [n for n, s in enumerate(steps) if 'check-actor' in s.get('run', '')][0]
        self.assertEqual(steps[i]['if'], "${{ github.event_name == 'repository_dispatch' }}")
        self.assertEqual(steps[i]['env']['TRIGGER'], '${{ github.triggering_actor }}')
        self.assertIn('validate', steps[i + 1]['run'])

    def test_given_the_workflow_then_it_listens_to_the_same_event_type_and_keeps_manual_dispatch(self):
        import yaml
        y = yaml.safe_load(open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')))
        on = y.get('on') or y[True]
        self.assertEqual(on['repository_dispatch']['types'], [POLICY['deploy']['event_type']])
        self.assertIn('workflow_dispatch', on)

    def test_given_the_workflow_then_payload_values_reach_it_only_through_env_and_are_validated_first(self):
        s = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertIn('github.event.client_payload.repo || inputs.repo', s)
        self.assertIn('nbci_deploy.py validate "$IN_REPO" "$IN_BRANCH" "$IN_SHA"', s)
        self.assertNotIn('client_payload', ''.join(l for l in s.splitlines(True) if l.lstrip().startswith('run:')))


class PilotGating(unittest.TestCase):
    def test_given_the_shipped_policy_then_the_two_first_pilots_are_one_fe_one_be_and_only_the_policy_live_repos_are_live_on_dev(self):
        d = POLICY['deploy']
        self.assertEqual(d['central_pilot'][:2], [FE, BE])
        self.assertEqual((d['mode'], sorted(d['live_repos']), d['event_type'], d['live_branches']),
                         ('live', sorted(LIVE), 'nb-deploy', ['develop']))

    def test_given_the_shipped_policy_then_all_live_pilots_are_live_on_develop_and_dry_run_on_main_and_qa(self):
        for repo in LIVE:
            self.assertTrue(D.old_deploy_disabled(POLICY, repo), repo)
            self.assertEqual(D.effective_mode(POLICY, repo, 'develop'), 'live', repo)
            self.assertEqual(D.effective_mode(POLICY, repo, 'main'), 'dry-run', repo)
            self.assertEqual(D.effective_mode(POLICY, repo, 'qa'), 'dry-run', repo)

    def test_given_mode_live_but_repo_not_in_live_repos_then_still_dry_run(self):
        self.assertEqual(D.effective_mode(pol(mode='live'), BE, 'develop'), 'dry-run')

    def test_given_mode_live_and_repo_listed_on_develop_then_live(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'live')

    def test_given_live_repo_on_main_then_dry_run_because_prod_is_not_a_live_branch(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.effective_mode(p, BE, 'main'), 'dry-run')

    def test_given_mode_dry_run_and_repo_listed_then_dry_run(self):
        self.assertEqual(D.effective_mode(pol(live_repos=[BE]), BE, 'develop'), 'dry-run')

    def test_given_a_non_pilot_repo_when_resolving_then_it_is_refused(self):
        with self.assertRaises(SystemExit):
            D.resolve(NOT, 'develop', POLICY)

    def test_given_every_pilot_then_it_has_a_service_config_for_each_central_branch(self):
        for r in POLICY['deploy']['central_pilot']:
            for b in POLICY['deploy']['central_branches']:
                self.assertIn(b, POLICY['deploy']['services'][r], (r, b))


class Rollout(unittest.TestCase):
    """Dry-run rollout of every repo whose old caller maps onto the central deploy (backend / vite-mfe)."""
    D_ = POLICY['deploy']
    BRANCHES = ('develop', 'main')
    ALL = dict(copy.deepcopy(POLICY), deploy=dict(D_, central_pilot=D_['central_pilot'] + D_['central_planned']))   # planned repos are not dispatched: resolve them as if they were
    ALL_REPOS = D_['central_pilot'] + D_['central_planned']

    def test_given_the_rollout_then_only_the_live_pilots_switch_their_old_deploy_off(self):
        d = self.D_
        self.assertEqual((d['mode'], sorted(d['live_repos']), d['live_branches']), ('live', sorted(LIVE), ['develop']))
        for r, svc in d['services'].items():
            if r in LIVE:
                self.assertIs(svc['old_deploy_disabled'], True, r)
            else:
                self.assertNotIn('old_deploy_disabled', svc, r)

    def test_given_the_rollout_then_every_pilot_has_a_service_and_every_service_is_a_pilot(self):
        d = self.D_
        self.assertEqual(sorted(self.ALL_REPOS), sorted(d['services']))
        self.assertEqual(len(self.ALL_REPOS), len(set(self.ALL_REPOS)))
        self.assertGreater(len(d['central_pilot']), 2)

    def test_given_the_gate_pilot_then_it_is_unchanged_by_the_deploy_rollout(self):
        self.assertEqual(POLICY['gate']['central_pilot'], [FE, BE])

    def test_given_every_pilot_then_resolve_works_for_both_branches_and_only_the_live_pilots_on_develop_are_live(self):
        for r in self.ALL_REPOS:
            for b in self.BRANCHES:
                c = D.resolve(r, b, self.ALL)
                self.assertEqual(c['mode'], 'live' if (r in LIVE and b == 'develop') else 'dry-run', (r, b))
                self.assertIn(c['kind'], ('backend', 'vite-mfe', 'vite-shell', 'nextjs', 'nextjs-standalone'), (r, b))
                if c['kind'] != 'vite-shell':   # the shell ships per target (targets[].nginx_root), not one target_dir
                    self.assertTrue(c['target_dir'].startswith('/'), (r, b))

    def test_given_a_backend_then_it_has_a_dir_health_path_and_an_int_port_per_branch(self):
        for r, s in self.D_['services'].items():
            if s['kind'] != 'backend':
                continue
            for b in self.BRANCHES:
                self.assertTrue(s.get(b, {}).get('service_dir', s.get('service_dir', '')).startswith(('/github/neonbee/', '/apps/neonbee/')), (r, b))
                c = D.resolve(r, b, self.ALL)
                self.assertIsInstance(c['port'], int, (r, b))
                self.assertTrue(c['health_path'].startswith('/'), (r, b))
                self.assertTrue(c['pm2_name'], (r, b))

    def test_given_two_backends_then_they_never_share_a_port_or_pm2_name_on_a_branch(self):
        for b in self.BRANCHES:
            ports, names = {}, {}
            for r, s in self.D_['services'].items():
                if s['kind'] != 'backend':
                    continue
                c = D.resolve(r, b, self.ALL)
                self.assertNotIn(c['port'], ports, (b, r, ports.get(c['port'])))
                self.assertNotIn(c['pm2_name'], names, (b, r, names.get(c['pm2_name'])))
                ports[c['port']] = names[c['pm2_name']] = r

    def test_given_a_frontend_then_each_branch_has_an_nginx_root_and_an_env_with_a_base_url(self):
        for r, s in self.D_['services'].items():
            if s['kind'] != 'vite-mfe':
                continue
            roots = set()
            for b in self.BRANCHES:
                c = D.resolve(r, b, self.ALL)
                self.assertTrue(c['nginx_root'].startswith('/var/www/'), (r, b))
                self.assertTrue(c.get('vite_env'), (r, b))
                if (r, b) != ('so360-client-portal-pwa', 'main'):   # the only root-hosted app (portal.neonbee.app/): no sub-path base
                    self.assertIn('VITE_BASE_URL=', c['vite_env'], (r, b))
                roots.add(c['nginx_root'])
            self.assertEqual(len(roots), 2, r)   # dev and prod must never share a web root

    def test_given_the_rollout_then_repos_that_need_design_stay_out(self):
        for r in NEEDS_DESIGN:
            self.assertNotIn(r, self.D_['services'], r)
            self.assertNotIn(r, self.D_['central_pilot'] + self.D_['central_planned'] + self.D_['live_repos'], r)

    def test_given_the_rollout_then_a_push_to_any_pilot_plans_a_dry_run_dispatch(self):
        for r in self.D_['central_pilot']:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/main'), POLICY)['mode'], 'dry-run', r)

    def test_given_batch_one_then_it_is_the_two_pilots_plus_eight_small_non_core_repos(self):
        pilot = self.D_['central_pilot']
        self.assertEqual(pilot[:2], [FE, BE])
        self.assertTrue(set(LIVE) <= set(pilot))   # the live pilots are still pilots (batch 3 adds dry-run pilots after them)
        for big in ('so360-core', 'so360-shell-fe', 'so360-storefront-api', 'so360-storefront-web-fe', 'so360-crm-be', 'so360-inbox-be', 'so360-connect-be'):   # neura-be is a dry-run pilot since batch 4
            self.assertNotIn(big, pilot)
        self.assertEqual(sorted(s for s in LIVE if self.D_['services'][s]['kind'] == 'backend' and s != BE), sorted(['so360-sign-be', 'so360-insight-be', 'so360-platform-help-be', 'so360-chat-be', 'so360-documents-be', 'so360-accounting-be', 'so360-contentforge-be', 'so360-flow-be', 'so360-folio-be', 'so360-timesheet-be', 'so360-people-connect-be',
            'so360-inventory-be', 'so360-manufacturing-be', 'so360-marketing-be', 'so360-neura-be', 'so360-projects-be', 'so360-signal-be', 'so360-subscription-be', 'so360-support-be', 'so360-lumen-be']))

    def test_given_the_planned_list_then_it_is_disjoint_from_batch_one_and_covers_the_rest_of_the_services(self):
        d = self.D_
        self.assertEqual(len(d['central_planned']), len(d['services']) - len(d['central_pilot']))
        self.assertFalse(set(d['central_pilot']) & set(d['central_planned']))
        self.assertEqual(sorted(d['central_pilot'] + d['central_planned']), sorted(d['services']))

    def test_given_a_planned_repo_then_a_push_is_never_dispatched_and_resolve_refuses_it(self):
        for r in self.D_['central_planned']:
            for ref in ('refs/heads/develop', 'refs/heads/main'):
                self.assertIsNone(D.plan(push(repo=r, ref=ref), POLICY), (r, ref))
        with self.assertRaises(SystemExit):
            D.resolve(self.D_['central_planned'][0], 'develop', POLICY)

    def test_given_the_schema_then_batch_one_stays_small_and_planned_is_a_listed_property(self):
        sch = json.load(open(os.path.join(ROOT, 'ci', 'policy.schema.json')))['properties']['deploy']
        self.assertLessEqual(sch['properties']['central_pilot']['maxItems'], 70)
        self.assertLessEqual(len(self.D_['central_pilot']), sch['properties']['central_pilot']['maxItems'])
        self.assertIn('central_planned', sch['required'])

    def test_given_every_repo_then_its_old_caller_values_are_carried(self):
        for r, s in self.D_['services'].items():
            if r in REMAINING:   # values carried by tests/test_nbci_deploy_kinds.py + test_nbci_deploy_vite_shell.py (parity per old caller)
                continue
            if s['kind'] == 'backend':
                self.assertIn('extra_env_secrets', s, r)
                for b in ('develop', 'qa', 'main'):
                    self.assertIsInstance(s[b]['pm2_instances'], int, (r, b))
                    self.assertIn('port', s[b], (r, b))
                self.assertEqual(s['qa']['port'] // 1000, 7, r)
            else:
                for b in ('develop', 'qa', 'main'):
                    self.assertIn('nginx_root', s[b], (r, b))
                self.assertTrue(s['main']['cf_purge_urls'].startswith('https://'), r)
                self.assertNotEqual(s['qa']['nginx_root'], s['develop']['nginx_root'], r)

    def test_given_the_shipped_policy_then_exactly_the_policy_live_repos_are_live_on_develop_and_nothing_else_anywhere(self):
        # given the shipped policy (mode live, live_branches = develop)
        d = self.D_
        want = {'so360-help-fe', 'so360-maintenance-be', 'so360-sign-be', 'so360-insight-be', 'so360-platform-help-be',
                'so360-platform-help-fe', 'so360-insight-fe', 'so360-signal-fe', 'so360-timesheet-fe',
                'so360-chat-be', 'so360-chat-fe', 'so360-accounting-fe', 'so360-client-portal-pwa',
                'so360-connect-fe', 'so360-crm-fe', 'so360-dailystore-admin-fe', 'so360-documents-be',
                'so360-accounting-be', 'so360-contentforge-be', 'so360-documents-fe', 'so360-flow-be', 'so360-flow-fe', 'so360-folio-be', 'so360-folio-fe', 'so360-forms-fe',
                'so360-projects-fe', 'so360-maintenance-fe', 'so360-manufacturing-fe', 'so360-support-fe', 'so360-sign-fe',
                'so360-fulfillment-fe', 'so360-inbox-fe', 'so360-inventory-fe', 'so360-neura-fe', 'so360-people-connect-fe',
                'so360-marketing-fe', 'so360-sign-public-fe', 'so360-timesheet-be', 'so360-people-connect-be',
                'so360-inventory-be', 'so360-manufacturing-be', 'so360-marketing-be', 'so360-neura-be', 'so360-projects-be', 'so360-signal-be', 'so360-subscription-be', 'so360-support-be', 'so360-lumen-be',
                'so360-sso-fe'}
        # when every pilot and every planned repo is evaluated on develop, main and qa
        got = {(r, b) for r in self.ALL_REPOS for b in ('develop', 'main', 'qa') if D.effective_mode(POLICY, r, b) == 'live'}
        # then exactly these repos are live, only on develop
        self.assertEqual(got, {(r, 'develop') for r in want})
        self.assertEqual(set(d['live_repos']), want)
        self.assertEqual(len(d['live_repos']), len(want))
        # and every planned repo stays dry-run on every branch
        for r in d['central_planned']:
            self.assertNotIn(r, d['live_repos'], r)
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)
            for b in ('develop', 'main', 'qa'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))
        # and nothing is live on main (prod) or qa (staging)
        self.assertNotIn('main', d['live_branches'])
        self.assertNotIn('qa', d['live_branches'])

    def test_given_the_shipped_policy_when_each_live_pilot_pushes_then_all_live_pilots_go_live_and_only_on_develop(self):
        # given the shipped policy (mode live, live_repos = the live pilots, live_branches = develop)
        pilot = list(LIVE)   # the live pilots (the dry-run-only pilots are covered by DryRunPilotBatch3)
        self.assertEqual(len(pilot), len(self.D_['live_repos']))
        self.assertTrue(set(pilot) <= set(self.D_['central_pilot']))
        for r in pilot:
            for b in ('develop', 'main', 'qa'):
                # when the pilot pushes / is resolved on that branch
                want = 'live' if (r in LIVE and b == 'develop') else 'dry-run'
                # then it is live for all live pilots on develop; dry-run everywhere else
                self.assertEqual(D.effective_mode(POLICY, r, b), want, (r, b))
                if b in self.D_['central_branches']:
                    self.assertEqual(D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)['mode'], want, (r, b))
                    self.assertEqual(D.resolve(r, b, POLICY)['mode'], want, (r, b))

    def test_given_mode_live_when_a_repo_is_not_in_live_repos_then_it_stays_dry_run_on_every_branch(self):
        # given the shipped live policy: every pilot is live, so the repos outside live_repos are the planned ones
        rest = list(self.D_['central_planned']) + [r for r in self.D_['central_pilot'] if r not in LIVE]
        self.assertTrue(rest)
        for r in rest:
            # then none of them declares its old deploy off and none is live on any branch
            self.assertNotIn(r, self.D_['live_repos'])
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)
            for b in ('develop', 'main', 'qa'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_the_shipped_policy_then_nothing_can_go_live_on_main(self):
        # given main (prod) is not a live branch
        self.assertNotIn('main', self.D_['live_branches'])
        # when any service, pilot or planned, is evaluated on main (even resolved as if piloted)
        for r in self.ALL_REPOS:
            # then it is dry-run
            self.assertEqual(D.effective_mode(POLICY, r, 'main'), 'dry-run', r)
            self.assertEqual(D.resolve(r, 'main', self.ALL)['mode'], 'dry-run', r)

    def test_given_a_planned_repo_under_the_live_policy_then_it_is_never_dispatched_and_never_live(self):
        # given a planned repo and the shipped live policy
        r = self.D_['central_planned'][0]
        for b in ('develop', 'main'):
            # when it pushes, then no dispatch is planned
            self.assertIsNone(D.plan(push(repo=r, ref='refs/heads/' + b), POLICY), (r, b))
            # and even if resolved as a pilot it is dry-run (not in live_repos, no old-deploy declaration)
            self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))
            self.assertEqual(D.resolve(r, b, self.ALL)['mode'], 'dry-run', (r, b))

    def test_given_an_unsupported_repo_then_no_plan(self):
        self.assertIsNone(D.plan(push(repo='neonbee-website'), POLICY))



class RemainingReposPlanned(unittest.TestCase):
    """The 8 remaining deployable repos are planned: values resolve, nothing dispatches, nothing goes live."""
    D_ = POLICY['deploy']

    def as_pilot(self, repo):
        p = copy.deepcopy(POLICY)
        p['deploy']['central_pilot'] = [repo]
        return p

    def test_given_the_shipped_policy_then_each_remaining_repo_is_planned_with_a_service_block(self):
        # given the shipped policy
        for r, kind in REMAINING.items():
            # then the repo is planned, has its own service block of the expected kind, and is neither piloted nor live
            self.assertIn(r, self.D_['central_planned'], r)
            self.assertEqual(self.D_['services'][r]['kind'], kind, r)
            self.assertNotIn(r, self.D_['central_pilot'] + self.D_['live_repos'], r)

    def test_given_a_remaining_repo_when_resolved_as_a_pilot_on_develop_and_main_then_it_resolves_dry_run(self):
        for r, kind in REMAINING.items():
            for b in ('develop', 'main'):
                # when it is resolved as if piloted
                c = D.resolve(r, b, self.as_pilot(r))
                # then the config resolves to its kind (prod may use the standalone Next.js build) and stays dry-run
                self.assertIn(c['kind'], (kind, kind + '-standalone') if b == 'main' else (kind,), (r, b))
                self.assertEqual(c['mode'], 'dry-run', (r, b))

    def test_given_a_remaining_repo_when_its_develop_config_resolves_then_it_targets_the_dev_vm(self):
        for r in REMAINING:
            # when develop is resolved
            c = D.resolve(r, 'develop', self.as_pilot(r))
            # then it goes to the standard dev VM with the shared keys only
            self.assertEqual((c['server_ip_secret'], c['ssh_key_secret']), ('SERVER_IP', ''), r)

    def test_given_the_shipped_policy_when_a_remaining_repo_pushes_then_nothing_is_dispatched(self):
        for r in REMAINING:
            for ref in ('refs/heads/develop', 'refs/heads/main', 'refs/heads/qa'):
                # when it pushes, then no central deploy is planned
                self.assertIsNone(D.plan(push(repo=r, ref=ref), POLICY), (r, ref))

    def test_given_the_shipped_policy_then_each_remaining_repo_stays_dry_run_on_develop_main_and_qa(self):
        for r in REMAINING:
            # given its old deploy is still on
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)
            self.assertNotIn('old_deploy_disabled', self.D_['services'][r], r)
            for b in ('develop', 'main', 'qa'):
                # then the effective mode is dry-run on every branch
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_mode_live_and_the_repo_in_live_repos_when_old_deploy_is_not_disabled_then_it_stays_dry_run(self):
        for r in REMAINING:
            # given someone adds it to live_repos without switching its old deploy off
            p = self.as_pilot(r)
            p['deploy']['live_repos'] = p['deploy']['live_repos'] + [r]
            # then it is still dry-run and flagged as a live conflict
            self.assertEqual(D.effective_mode(p, r, 'develop'), 'dry-run', r)
            self.assertIn(r, D.live_conflicts(p), r)

    def test_given_the_remaining_backends_then_their_env_secret_names_are_in_the_deploy_allow_list(self):
        # given the backend .env allow-list the central workflow maps (NBS_<NAME>)
        need = D.needed_secrets(POLICY, 'env')
        for r, kind in REMAINING.items():
            if kind != 'backend':
                continue
            # then every extra_env_secrets name of the remaining backends is allowed
            self.assertTrue(self.D_['services'][r]['extra_env_secrets'], r)
            self.assertLessEqual(set(self.D_['services'][r]['extra_env_secrets']), need, r)


class Handling(unittest.TestCase):
    def run_handle(self, pushes, dry, seen=None, gh=None, policy=POLICY):
        calls, logs = [], []
        def fake(path, method='GET', body=None):
            calls.append((path, method, body))
            if gh:
                raise gh
        done = D.handle_pushes(fake, pushes, policy, {} if seen is None else seen, 1000, dry, lambda *a: logs.append(a))
        return done, calls, logs

    def test_given_dry_run_controller_then_it_logs_and_calls_no_api(self):
        done, calls, logs = self.run_handle([push()], dry=True)
        self.assertEqual((len(done), calls), (1, []))
        self.assertEqual(logs[0][0], 'DRY central deploy')

    def test_given_a_live_controller_then_one_post_to_the_dispatch_endpoint(self):
        done, calls, _ = self.run_handle([push()], dry=False)
        self.assertEqual([(c[0].endswith('/neonbee-devops/dispatches'), c[1], c[2]['event_type']) for c in calls], [(True, 'POST', 'nb-deploy')])

    def test_given_the_same_sha_delivered_twice_then_one_dispatch(self):
        done, calls, _ = self.run_handle([push(), push()], dry=False)
        self.assertEqual((len(done), len(calls)), (1, 1))

    def test_given_a_dedupe_entry_older_than_the_window_then_it_dispatches_again(self):
        seen = {'%s@develop@%s' % (BE, SHA): 1000 - POLICY['deploy']['dedupe_s'] - 1}
        done, calls, _ = self.run_handle([push()], dry=False, seen=seen)
        self.assertEqual(len(calls), 1)

    def test_given_a_dispatch_error_then_nothing_raises_and_a_redelivery_may_retry(self):
        seen = {}
        done, calls, logs = self.run_handle([push()], dry=False, seen=seen, gh=RuntimeError('403'))
        self.assertEqual((done, seen), ([], {}))
        self.assertEqual(logs[-1][0], 'central deploy dispatch failed')

    def test_given_non_pilot_and_pilot_pushes_then_only_the_pilot_dispatches(self):
        done, calls, _ = self.run_handle([push(repo=NOT), push(repo=FE, ref='refs/heads/main')], dry=False)
        self.assertEqual([p['repo'] for p in done], [FE])


class ArtifactLayout(unittest.TestCase):
    def test_given_a_backend_then_the_artifact_ships_prod_node_modules_so_the_vm_runs_no_npm(self):
        lay = D.layout('backend')
        self.assertTrue(lay['prod_deps'])
        self.assertEqual(set(lay['must_exist']), {'dist', 'package.json', 'package-lock.json', 'node_modules'})

    def test_given_a_backend_then_vm_owned_files_are_never_deleted_by_the_sync(self):
        ex = D.layout('backend')['excludes']
        for f in ('.env*', '.slot', 'dist-prev'):
            self.assertIn(f, ex)

    def test_given_a_frontend_then_the_artifact_is_the_dist_contents_with_no_node_modules(self):
        lay = D.layout('vite-mfe')
        self.assertFalse(lay['prod_deps'])
        self.assertEqual(lay['must_exist'], ['index.html'])

    def test_given_an_unknown_kind_then_layout_is_refused(self):
        with self.assertRaises(ValueError):
            D.layout('docker')

    def test_given_a_built_frontend_when_staged_then_index_html_sits_at_the_artifact_root(self):
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, 'app', 'dist', 'assets'))
            open(os.path.join(t, 'app', 'dist', 'index.html'), 'w').write('x')
            out = D.stage('vite-mfe', os.path.join(t, 'app'), os.path.join(t, 'out'))
            self.assertEqual(D.verify('vite-mfe', out), [])
            self.assertTrue(os.path.isdir(os.path.join(out, 'assets')))

    def test_given_a_backend_artifact_without_node_modules_then_verify_names_it(self):
        with tempfile.TemporaryDirectory() as t:
            for n in ('dist',):
                os.makedirs(os.path.join(t, n))
            for n in ('package.json', 'package-lock.json'):
                open(os.path.join(t, n), 'w').write('{}')
            self.assertEqual(D.verify('backend', t), ['node_modules'])

    def test_given_dev_only_packages_inside_node_modules_then_they_are_reported(self):
        pkg = {'dependencies': {'express': '1'}, 'devDependencies': {'jest': '1', 'express': '1', 'typescript': '5'}}
        self.assertEqual(D.devdep_leaks(pkg, ['express', 'jest', 'left-pad']), ['jest'])

    def test_given_a_clean_prod_install_then_no_leaks(self):
        self.assertEqual(D.devdep_leaks({'dependencies': {'a': '1'}, 'devDependencies': {'jest': '1'}}, ['a']), [])


class Resolve(unittest.TestCase):
    def test_given_the_backend_on_develop_then_dev_vm_dir_port_and_pm2_name(self):
        c = D.resolve(BE, 'develop', POLICY)
        self.assertEqual((c['target_dir'], c['port'], c['pm2_name'], c['env_target']),
                         ('/github/neonbee-dev/so360-maintenance-be', 6058, 'maintenance-be-dev', 'dev'))

    def test_given_the_backend_on_main_then_prod_port_and_the_prod_pm2_name_and_dry_run(self):
        c = D.resolve(BE, 'main', POLICY)
        self.assertEqual((c['target_dir'], c['port'], c['pm2_name'], c['mode']),
                         ('/github/neonbee/so360-maintenance-be', 8058, 'maintenance-prod', 'dry-run'))

    def test_given_the_frontend_on_develop_then_its_nginx_root_and_vite_env(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertEqual(c['target_dir'], '/var/www/dev-cdn.skyoffice360.com/html/contact-support')
        self.assertIn('VITE_BASE_URL=https://dev-cdn', c['vite_env'])

    def test_given_retry_values_then_they_come_from_the_policy_not_the_workflow(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertEqual((c['ci_attempts'], c['health_checks']), (POLICY['retries']['npm_ci_attempts'], POLICY['retries']['health_checks']))


class InputValidation(unittest.TestCase):
    def test_given_expected_shapes_then_no_errors(self):
        self.assertEqual(D.validate_inputs(BE, 'develop', SHA), [])

    def test_given_a_shell_metacharacter_in_repo_then_refused(self):
        for bad in ('x;rm -rf /', 'a b', '$(id)', '', '..', 'a/b', 'x`id`'):
            self.assertIn('repo', D.validate_inputs(bad, 'main', SHA), bad)

    def test_given_a_branch_other_than_develop_qa_or_main_then_refused(self):
        for bad in ('staging', 'prod', 'main;id', 'qa ', ''):
            self.assertIn('branch', D.validate_inputs(BE, bad, SHA), bad)
        for ok in ('develop', 'qa', 'main'):
            self.assertEqual(D.validate_inputs(BE, ok, SHA), [], ok)

    def test_given_a_non_40_hex_sha_then_refused(self):
        for bad in ('abc', 'A' * 40, 'g' * 40, SHA + 'a', ''):
            self.assertIn('sha', D.validate_inputs(BE, 'main', bad), bad)

    def test_given_the_workflow_then_no_input_is_interpolated_in_a_run_script(self):
        import re
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        for m in re.finditer(r'\n\s+run: \|\n((?:\s{10,}.*\n|\n)+)', y):
            self.assertNotIn('${{ inputs.', m.group(1))
            self.assertNotIn('client_payload', m.group(1))

    def test_given_the_workflow_then_no_pat_fallback_and_no_persisted_credentials(self):
        import re
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        # the only PAT use is the soft swagger publish on the deploy job (no fetch/checkout fallback), mapped by name
        sw = '          NBS_PAT_TOKEN: ${{ secrets.PAT_TOKEN }}\n'
        self.assertEqual(y.count('PAT_TOKEN'), 2)
        self.assertEqual(y.count(sw), 1)
        self.assertEqual([s.get('name', '')[:15] for s in deploy_steps() if 'NBS_PAT_TOKEN' in (s.get('env') or {})], ['Publish swagger'])
        self.assertEqual(len(re.findall(r'uses: actions/checkout@', y)), len(re.findall(r'persist-credentials: false', y)))
        self.assertIn('permission-contents: read', y)
        self.assertIn('so360-shell-fe', y)


class LiveNeedsOldDeployOff(unittest.TestCase):
    def test_given_the_shipped_policy_then_no_live_repo_lacks_old_deploy_disabled(self):
        self.assertEqual(D.live_conflicts(POLICY), [])

    def test_given_a_live_repo_without_the_declaration_then_it_is_a_conflict_and_stays_dry_run(self):
        p = pol(mode='live', live_repos=[BE])
        self.assertEqual(D.live_conflicts(p), [BE])
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'dry-run')

    def test_given_the_declaration_then_no_conflict_and_live(self):
        p = pol(mode='live', live_repos=[BE])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual(D.live_conflicts(p), [])
        self.assertEqual(D.effective_mode(p, BE, 'develop'), 'live')


class Pm2Reload(unittest.TestCase):
    def jl(self, *apps):
        return json.dumps([{'name': n, 'pid': pid, 'pm2_env': {'status': s}} for n, pid, s in apps])

    def test_given_new_pids_online_then_reload_ok(self):
        self.assertTrue(D.reload_ok([10, 11], self.jl(('a', 20, 'online'), ('a', 21, 'online')), 'a'))

    def test_given_an_old_pid_still_serving_then_not_ok(self):
        self.assertFalse(D.reload_ok([10, 11], self.jl(('a', 20, 'online'), ('a', 11, 'online')), 'a'))

    def test_given_a_new_instance_errored_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('a', 20, 'errored')), 'a'))

    def test_given_the_app_is_missing_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('other', 20, 'online')), 'a'))

    def test_given_pid_zero_then_not_ok(self):
        self.assertFalse(D.reload_ok([10], self.jl(('a', 0, 'online')), 'a'))

    def test_given_jlist_then_pids_are_those_of_the_named_app_only(self):
        self.assertEqual(D.pm2_pids(self.jl(('a', 5, 'online'), ('b', 9, 'online')), 'a'), ([5], True))

    def test_given_the_workflow_then_a_failed_reload_restores_prev_and_exits_non_zero(self):
        y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()
        self.assertIn("'$prevd/' '$tgt/'", y)
        self.assertIn('restore "health check failed"', y)
        self.assertIn('restore "pm2 did not come online on a new pid"', y)


class LivePathGuards(unittest.TestCase):
    Y = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()

    def test_given_the_snapshot_step_then_it_cannot_be_swallowed_and_aborts_before_rsync(self):
        i = self.Y.index('rollback snapshot')
        line = self.Y[self.Y.rindex('\n', 0, i - 200):i]
        self.assertIn("rsync -a --delete '$tgt/' '$prevd/'", line)
        self.assertNotIn('|| true', line)
        self.assertIn('exit 1', self.Y[i:i + 120])
        self.assertLess(i, self.Y.index('rsync -az --delete'))

    def test_given_pm2_pid_capture_fails_or_is_empty_then_the_restore_path_runs(self):
        self.assertRegex(self.Y, r'pm2-pids "\$pm2n"\) \|\| restore "could not read the current pm2 pids"')
        self.assertIn('[ -n "$prev" ] || restore', self.Y)
        self.assertLess(self.Y.index('restore() {'), self.Y.index('prev=$(ssh'))

    def test_given_a_frontend_then_its_snapshot_is_outside_the_web_root(self):
        c = D.resolve(FE, 'develop', POLICY)
        self.assertTrue(c['prev_dir'].startswith('/var/lib/nbci-deploy/'))
        self.assertFalse(c['prev_dir'].startswith(c['target_dir']))
        self.assertNotIn('/var/www', c['prev_dir'])

    def test_given_a_backend_then_its_snapshot_is_the_sibling_prev_dir(self):
        self.assertEqual(D.resolve(BE, 'main', POLICY)['prev_dir'], '/github/neonbee/so360-maintenance-be-prev')

    def test_given_the_workflow_then_every_job_pins_gcp_labels_and_never_the_contabo_pool(self):
        import re, yaml
        y = yaml.safe_load(self.Y)
        for job, d in y['jobs'].items():
            self.assertIsInstance(d['runs-on'], list, job)
            self.assertNotIn('runner-vm', d['runs-on'], job)
            self.assertNotIn('nb-pool', d['runs-on'], job)
        self.assertNotIn('nb-route@', self.Y)
        self.assertNotRegex(self.Y, r'nb-pool|lane-burst|contabo|runner-vm|burst')


class NodeAbi(unittest.TestCase):
    def test_given_equal_abi_then_match(self):
        self.assertTrue(D.abi_match('127\n', '127'))

    def test_given_different_abi_then_mismatch(self):
        self.assertFalse(D.abi_match('127', '115'))

    def test_given_an_empty_vm_answer_then_mismatch(self):
        self.assertFalse(D.abi_match('127', ''))
        self.assertFalse(D.abi_match('', ''))

    def test_given_the_cli_with_a_mismatch_then_exit_1(self):
        self.assertEqual(D.main(['x', 'abi-check', '127', '115']), 1)
        self.assertEqual(D.main(['x', 'abi-check', '127', '127']), 0)


class BackendExcludes(unittest.TestCase):
    def test_given_a_backend_then_logs_uploads_env_and_ecosystem_are_never_deleted(self):
        ex = D.layout('backend')['excludes']
        for f in ('logs', 'uploads', '.env*', 'ecosystem.config*'):
            self.assertIn(f, ex)


class HookNeverStallsController(unittest.TestCase):
    def test_given_the_nbci_hook_then_it_is_wrapped_in_try_except_that_logs(self):
        s = open(os.path.join(ROOT, 'runner', 'controller', 'nbci.py')).read()
        i = s.index('D.handle_pushes(')
        block = s[i - 200:i + 400]
        self.assertIn('try:', block)
        self.assertIn("except Exception as e:", block)
        self.assertIn("log('central deploy hook failed', e)", block)

    def test_given_a_broken_policy_then_handle_pushes_raises_so_the_wrapper_is_needed(self):
        with self.assertRaises(Exception):
            D.handle_pushes(lambda *a: None, [push()], {}, {}, 1, True, lambda *a: None)


class OldWorkflowsUntouched(unittest.TestCase):
    def test_given_phase_5_then_the_per_repo_reusable_deploy_workflows_still_exist(self):
        for f in ('neonbee-deploy-backend.yml', 'neonbee-deploy-vite-mfe.yml', 'neonbee-rollback.yml'):
            self.assertTrue(os.path.exists(os.path.join(ROOT, '.github', 'workflows', f)), f)


class RetiredMobility(unittest.TestCase):
    """Mobility module retired 2026-12-05 (Pulse b4a3b772): neither repo is in any central deploy list or service block."""
    D_ = POLICY['deploy']

    def test_given_the_shipped_policy_when_every_deploy_list_is_read_then_neither_mobility_repo_is_in_it(self):
        # given the shipped policy; when reading pilot, planned, live lists and the services map; then neither retired repo appears
        for r in RETIRED:
            for key in ('central_pilot', 'central_planned', 'live_repos'):
                self.assertNotIn(r, self.D_[key], (r, key))
            self.assertNotIn(r, self.D_['services'], r)

    def test_given_a_push_to_develop_qa_or_main_when_planned_then_no_dispatch_is_produced(self):
        # given a push of a retired repo on every branch; when planned; then there is no dispatch
        for r in RETIRED:
            for b in ('develop', 'qa', 'main'):
                self.assertIsNone(D.plan(push(repo=r, ref='refs/heads/' + b), POLICY), (r, b))

    def test_given_a_retired_repo_when_resolved_on_develop_qa_or_main_then_it_is_refused_and_never_live(self):
        # given a retired repo; when resolved on any branch; then resolve refuses it and its effective mode is never live
        for r in RETIRED:
            for b in ('develop', 'qa', 'main'):
                with self.assertRaises(SystemExit, msg=(r, b)):
                    D.resolve(r, b, POLICY)
                self.assertNotEqual(D.effective_mode(POLICY, r, b), 'live', (r, b))


if __name__ == '__main__':
    unittest.main()


class TestDeploySshMatchesOldWorkflows(unittest.TestCase):
    """Dry-run failed with 'Permission denied (publickey)': the VM key was not loaded. The old reusable workflows load
    CONTABO_SSH_KEY and DIGITALOCEAN_SSH_KEY into the agent, so central-deploy must too (secrets via env:, never in run:)."""

    @classmethod
    def setUpClass(cls):
        import os, yaml
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        wf = os.path.join(root, '.github', 'workflows')
        cls.new = yaml.safe_load(open(os.path.join(wf, 'deploy.yml')))
        cls.old = open(os.path.join(wf, 'neonbee-deploy-backend.yml')).read()
        steps = cls.new['jobs']['deploy']['steps']
        cls.ssh = next(s for s in steps if s.get('name') == 'SSH agent')

    def test_given_old_workflow_when_ssh_keys_then_both_secrets_loaded(self):
        self.assertIn('secrets.CONTABO_SSH_KEY', self.old)
        self.assertIn('secrets.DIGITALOCEAN_SSH_KEY', self.old)
        env = ' '.join(str(v) for v in self.ssh['env'].values())
        self.assertIn('secrets.CONTABO_SSH_KEY', env)
        self.assertIn('secrets.DIGITALOCEAN_SSH_KEY', env)

    def test_given_ssh_step_when_run_then_no_secret_expression_in_run(self):
        self.assertNotIn('secrets.', self.ssh['run'])
        self.assertEqual(self.ssh['run'].count('| ssh-add -'), 2)

    def test_given_a_publickey_denial_then_a_probe_runs_before_rsync_and_names_the_secret_scope(self):
        steps = self.new['jobs']['deploy']['steps']
        names = [x.get('name', '') for x in steps]
        probe = next(i for i, n in enumerate(names) if n.startswith('SSH probe'))
        self.assertLess(names.index('SSH agent'), probe)
        self.assertLess(probe, next(i for i, n in enumerate(names) if n.startswith('rsync the artifact')))
        run = steps[probe]['run']
        self.assertIn('BatchMode=yes', run)
        self.assertIn('CONTABO_SSH_KEY', run)
        self.assertNotIn('secrets.', run)

    def test_given_the_second_key_fails_to_load_then_it_is_reported_not_swallowed(self):
        self.assertNotIn('2>/dev/null', next(l for l in self.ssh['run'].splitlines() if 'SSH_KEY_DO"' in l and 'ssh-add' in l))
        self.assertIn('ssh-add -l', self.ssh['run'])


# ── Central deploy inputs the old per-repo callers carried (Pulse b4a3b772) ─────────────────────────────────────
WF = open(os.path.join(ROOT, '.github', 'workflows', 'deploy.yml')).read()


def deploy_steps():
    import yaml
    return yaml.safe_load(WF)['jobs']['deploy']['steps']


def step(prefix):
    return next(s for s in deploy_steps() if s.get('name', '').startswith(prefix))


def mapped_secrets(st):
    """Secret names a step maps; every secret env var must be NBS_<NAME>: ${{ secrets.<NAME> }} (nothing else)."""
    out = set()
    for k, v in (st.get('env') or {}).items():
        if 'secrets' in str(v) and k.startswith(D.SECRET_ENV_PREFIX):
            n = k[len(D.SECRET_ENV_PREFIX):]
            assert v == '${{ secrets.%s }}' % n, (k, v)
            out.add(n)
    return out


def with_services(**svc):
    """POLICY copy where the maintenance backend / help frontend entries are patched (per-branch dicts merge)."""
    p = copy.deepcopy(POLICY)
    for repo, patch in svc.items():
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(p['deploy']['services'][repo].get(k), dict):
                p['deploy']['services'][repo][k].update(v)
            else:
                p['deploy']['services'][repo][k] = v
    return p


def be_policy(**top):
    return with_services(**{BE: top})


class ExtraEnv(unittest.TestCase):
    SEC = {'SUPABASE_URL': 'u-prod', 'SUPABASE_URL_DEV': 'u-dev', 'SUPABASE_URL_STAGING': 'u-stg', 'SUPABASE_ANON_KEY': 'a-prod',
           'SUPABASE_SERVICE_KEY': 's-prod', 'JWT_SECRET': 'j-prod', 'JWT_SECRET_DEV': 'j-dev', 'JWT_SECRET_STAGING': 'j-stg',
           'CORS_ORIGINS_PROD': 'https://dashboard.neonbee.app', 'CORS_ORIGINS_DEV': 'https://dev', 'CORS_ORIGINS_STAGING': 'https://stg',
           'ENCRYPTION_KEY': 'enc', 'CORE_INTERNAL_KEY': 'core-key', 'ANTHROPIC_API_KEY': 'anth-prod', 'ANTHROPIC_API_KEY_DEV': 'anth-dev',
           'STOREFRONT_JWT_SECRET': 'sf-prod', 'STOREFRONT_JWT_SECRET_STAGING': 'sf-stg'}

    def render(self, branch='develop', secrets=None, pol=None, **cfg_patch):
        pol = pol or be_policy(extra_env_secrets=['CORE_INTERNAL_KEY', 'ANTHROPIC_API_KEY', 'STOREFRONT_JWT_SECRET'])
        pol['deploy']['central_branches'] = ['develop', 'qa', 'main']
        cfg = dict(D.resolve(BE, branch, pol), **cfg_patch)
        text, keys, missing = D.render_env(cfg, self.SEC if secrets is None else secrets, SHA)
        return dict(l.split('=', 1) for l in text.splitlines()), keys, missing

    def test_given_a_backend_on_develop_then_the_old_header_dev_secrets_and_extra_env_are_written(self):
        env, _, missing = self.render('develop', pol=be_policy(extra_env_secrets=['CORE_INTERNAL_KEY'], develop={'extra_env': 'CORE_BE_URL=http://127.0.0.1:6000\nFEATURE=on'}))
        self.assertEqual((env['NODE_ENV'], env['RELEASE_SHA'], env['SERVICE_PORT_BAND'], env['PORT']), ('development', SHA, '6000', '6058'))
        self.assertEqual((env['SUPABASE_URL'], env['JWT_SECRET'], env['CORS_ORIGINS']), ('u-dev', 'j-dev', 'https://dev'))
        self.assertEqual((env['CORE_INTERNAL_KEY'], env['CORE_BE_URL'], env['FEATURE']), ('core-key', 'http://127.0.0.1:6000', 'on'))

    def test_given_a_backend_on_main_then_prod_secret_names_and_cors_prod_are_used(self):
        env, _, _ = self.render('main')
        self.assertEqual((env['NODE_ENV'], env['SERVICE_PORT_BAND'], env['SUPABASE_URL'], env['JWT_SECRET'], env['CORS_ORIGINS']),
                         ('production', '8000', 'u-prod', 'j-prod', 'https://dashboard.neonbee.app'))
        self.assertEqual((env['ANTHROPIC_API_KEY'], env['STOREFRONT_JWT_SECRET']), ('anth-prod', 'sf-prod'))

    def test_given_dev_and_staging_then_the_separate_test_keys_win_over_the_prod_ones(self):
        dev, _, _ = self.render('develop')
        qa, _, _ = self.render('qa')
        self.assertEqual(dev['ANTHROPIC_API_KEY'], 'anth-dev')
        self.assertEqual((qa['ANTHROPIC_API_KEY'], qa['STOREFRONT_JWT_SECRET'], qa['SUPABASE_URL'], qa['NODE_ENV'], qa['SERVICE_PORT_BAND']),
                         ('anth-dev', 'sf-stg', 'u-stg', 'staging', '7000'))

    def test_given_a_dev_key_is_absent_then_dev_falls_back_to_the_prod_secret(self):
        env, _, _ = self.render('develop', secrets=dict(self.SEC, ANTHROPIC_API_KEY_DEV='', JWT_SECRET_DEV=''))
        self.assertEqual((env['ANTHROPIC_API_KEY'], env['JWT_SECRET']), ('anth-prod', 'j-prod'))

    def test_given_a_listed_secret_this_run_cannot_see_then_it_is_reported_by_name_and_not_written(self):
        sec = {k: v for k, v in self.SEC.items() if k != 'CORE_INTERNAL_KEY'}
        env, keys, missing = self.render('main', secrets=sec)
        self.assertNotIn('CORE_INTERNAL_KEY', env)
        self.assertEqual(missing, ['CORE_INTERNAL_KEY'])

    def test_given_an_empty_extra_env_value_then_the_line_is_dropped_like_the_old_sed(self):
        env, _, _ = self.render('main', pol=be_policy(main={'extra_env': 'A=1\nB=\nC=x=y'}))
        self.assertEqual((env['A'], env['C']), ('1', 'x=y'))
        self.assertNotIn('B', env)

    def test_given_a_key_set_twice_then_the_last_one_wins_and_it_is_written_once(self):
        env, keys, _ = self.render('main', pol=be_policy(main={'extra_env': 'PORT=9999'}))
        self.assertEqual((env['PORT'], keys.count('PORT')), ('9999', 1))

    def test_given_a_secret_with_a_newline_then_it_is_refused_not_written_broken(self):
        with self.assertRaises(SystemExit):
            self.render('main', secrets=dict(self.SEC, CORE_INTERNAL_KEY='a\nb=c'))

    def test_given_the_firebase_service_account_then_it_is_written_base64_as_the_old_prod_deploy_did(self):
        import base64
        sa = '{"type": "service_account"}'
        env, _, _ = self.render('main', pol=be_policy(extra_env_secrets=['FIREBASE_SERVICE_ACCOUNT']), secrets=dict(self.SEC, FIREBASE_SERVICE_ACCOUNT=sa))
        self.assertEqual(base64.b64decode(env['FIREBASE_SERVICE_ACCOUNT_B64']).decode(), sa)
        self.assertNotIn('FIREBASE_SERVICE_ACCOUNT', env)

    def test_given_a_bad_extra_env_line_or_secret_name_then_resolve_refuses(self):
        for patch in ({'main': {'extra_env': 'not a pair'}}, {'main': {'extra_env': '1BAD=x'}}, {'extra_env_secrets': ['lower']},
                      {'extra_env_secrets': ['A; rm -rf /']}):
            with self.assertRaises(SystemExit, msg=patch):
                D.resolve(BE, 'main', be_policy(**patch))

    def test_given_no_extra_env_in_policy_then_resolve_defaults_to_empty(self):
        p = copy.deepcopy(POLICY)
        for k in ('extra_env', 'extra_env_secrets'):
            p['deploy']['services'][BE].pop(k, None)
            for b in ('develop', 'main', 'qa'):
                p['deploy']['services'][BE].get(b, {}).pop(k, None)
        c = D.resolve(BE, 'main', p)
        self.assertEqual((c['extra_env'], c['extra_env_secrets']), ('', []))

    def test_given_the_vm_has_an_env_then_ci_keys_win_and_vm_only_keys_are_kept(self):
        self.assertEqual(D.merge_env('A=new\nB=2\n', 'A=old\nVM_ONLY=keep\n# c\n'), 'A=new\nB=2\nVM_ONLY=keep\n')

    def test_merge_env_drops_junk_line_in_existing_vm_env(self):
        # given a VM .env with a non KEY=value line (neura-be dev, run 48807041792), when merged, then it is dropped and the deploy proceeds
        self.assertEqual(D.merge_env('A=new\n', 'Neonbee-ai/x-neura-be\nVM_ONLY=keep\n'), 'A=new\nVM_ONLY=keep\n')

    def test_merge_env_still_refuses_junk_in_ci_text(self):
        with self.assertRaises(SystemExit):
            D.merge_env('junk\n', '')

    def test_given_the_shipped_backends_then_extra_env_comes_from_the_old_caller(self):
        s = POLICY['deploy']['services'][BE]
        self.assertIn('CORE_BE_URL=http://127.0.0.1:6000', s['develop']['extra_env'])
        self.assertIn('CORE_BE_URL=http://127.0.0.1:8000', s['main']['extra_env'])
        self.assertIn('NB_SCHEDULER_DB_LOCK=true', s['main']['extra_env'])      # prod caller only
        self.assertNotIn('NB_SCHEDULER_DB_LOCK', s['develop']['extra_env'])
        self.assertIn('MAINTENANCE_INTERNAL_KEY', s['extra_env_secrets'])
        self.assertNotIn('SUPABASE_URL', s['extra_env_secrets'])               # base secrets are code, not per service

    def test_given_the_cli_when_rendering_then_the_file_is_private_and_only_key_names_are_printed(self):
        import subprocess, stat
        with tempfile.TemporaryDirectory() as t:
            out = os.path.join(t, 'env.ci')
            env = dict(os.environ, CFG=json.dumps(D.resolve(BE, 'main', POLICY)), IN_SHA=SHA,
                       NBS_SUPABASE_URL='sekret-url-value', NBS_MAINTENANCE_INTERNAL_KEY='sekret-key-value')
            r = subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'env-render', out], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn('sekret', r.stdout + r.stderr)
            self.assertIn('MAINTENANCE_INTERNAL_KEY', r.stdout)
            self.assertIn('SUPABASE_URL=sekret-url-value', open(out).read())
            self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_given_strict_and_a_missing_secret_then_the_cli_refuses_so_a_live_deploy_never_ships_an_incomplete_env(self):
        import subprocess
        with tempfile.TemporaryDirectory() as t:
            env = dict(os.environ, CFG=json.dumps(D.resolve(BE, 'main', POLICY)), IN_SHA=SHA)
            cli = lambda *a: subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'env-render', os.path.join(t, 'e'), *a], env=env, capture_output=True, text=True)
            self.assertEqual((cli().returncode, cli('--strict').returncode), (0, 1))

    def test_given_the_workflow_then_secrets_reach_the_env_step_only_through_env_and_the_env_is_written_after_rsync_before_activation(self):
        names = [s.get('name', '') for s in deploy_steps()]
        st = step('Write the service .env')
        self.assertEqual(mapped_secrets(st), D.needed_secrets(POLICY, 'env'))
        self.assertNotIn('secrets.', st['run'])
        self.assertLess([n.startswith('rsync the artifact') for n in names].index(True), names.index(st['name']))
        self.assertLess(names.index(st['name']), [n.startswith('Activate') for n in names].index(True))
        self.assertIn('--strict', st['run'])
        self.assertIn('env-merge', st['run'])


class SecretAllowList(unittest.TestCase):
    """2026-12-04: #248 passed toJSON(secrets) to three deploy steps -> every secret visible to neonbee-devops (App key,
    SSH keys, PULSE_TOKEN, ...) in one env var, and GitHub refused the run (action_required, zero jobs)."""
    CONTROL = ('NBCI_APP_PRIVATE_KEY', 'CONTABO_SSH_KEY', 'DIGITALOCEAN_SSH_KEY', 'PULSE_TOKEN', 'AQA_AUTOFIX_ANTHROPIC_KEY')

    def test_given_the_central_workflows_then_the_whole_secrets_context_is_never_passed(self):
        for wf in ('deploy.yml', 'gate.yml'):
            txt = open(os.path.join(ROOT, '.github', 'workflows', wf)).read()
            import re
            self.assertIsNone(re.search(r'(?i)tojson\(\s*secrets\s*\)', txt), wf)
            self.assertIsNone(re.search(r'secrets\[', txt), wf)          # no dynamic secrets[...] lookups either

    def test_given_every_deploy_step_then_secrets_come_only_as_named_nbs_vars_or_the_fixed_ssh_and_ip_ones(self):
        fixed = {'SSH_KEY', 'SSH_KEY_DO', 'SERVER_IP'}
        for st in deploy_steps():
            for k, v in (st.get('env') or {}).items():
                if 'secrets' in str(v):
                    self.assertTrue(k in fixed or k.startswith(D.SECRET_ENV_PREFIX), (st.get('name'), k))
            mapped_secrets(st)

    def test_given_the_policy_then_the_env_step_maps_exactly_the_needed_names_and_no_control_plane_secret(self):
        env = mapped_secrets(step('Write the service .env'))
        self.assertEqual(env, D.needed_secrets(POLICY, 'env'))
        allm = set().union(*(mapped_secrets(s) for s in deploy_steps()))
        for n in self.CONTROL:
            self.assertNotIn(n, allm)

    def test_given_a_service_lists_a_control_plane_secret_then_resolve_refuses(self):
        for n in self.CONTROL + ('PAT_TOKEN',):
            with self.assertRaises(SystemExit, msg=n):
                D.resolve(BE, 'main', with_services(**{BE: {'extra_env_secrets': [n]}}))

    def test_given_nbs_env_vars_then_only_those_are_read_and_empty_ones_are_dropped(self):
        got = D.secrets_from_env({'NBS_A': 'x', 'NBS_B': '', 'SSH_KEY': 'k', 'NBCI_APP_PRIVATE_KEY': 'p'})
        self.assertEqual(got, {'A': 'x'})

    def test_given_the_cli_then_a_secret_outside_the_nbs_allow_list_is_never_rendered(self):
        import subprocess
        with tempfile.TemporaryDirectory() as t:
            out = os.path.join(t, 'env.ci')
            env = dict(os.environ, CFG=json.dumps(D.resolve(BE, 'main', POLICY)), IN_SHA=SHA,
                       SECRETS_JSON=json.dumps({'MAINTENANCE_INTERNAL_KEY': 'from-json'}), NBS_SUPABASE_URL='u')
            r = subprocess.run([sys.executable, os.path.join(ROOT, 'runner', 'controller', 'nbci_deploy.py'), 'env-render', out], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            body = open(out).read()
            self.assertIn('SUPABASE_URL=u', body)
            self.assertNotIn('from-json', body)


class Pm2Instances(unittest.TestCase):
    def test_given_the_shipped_backend_then_prod_runs_two_instances_and_dev_one_like_the_old_callers(self):
        self.assertEqual(D.resolve(BE, 'main', POLICY)['pm2_instances'], 2)
        self.assertEqual(D.resolve(BE, 'develop', POLICY)['pm2_instances'], 1)
        self.assertEqual((D.resolve(BE, 'main', POLICY)['pm2_max_memory'], D.resolve(BE, 'develop', POLICY)['pm2_max_memory']), ('500M', '400M'))

    def test_given_a_policy_value_then_it_wins_over_the_old_reusable_defaults(self):
        c = D.resolve(BE, 'main', be_policy(main={'pm2_instances': 4, 'pm2_max_memory': '800M'}))
        self.assertEqual((c['pm2_instances'], c['pm2_max_memory']), (4, '800M'))

    def test_given_no_policy_value_then_the_old_reusable_defaults_apply(self):
        p = copy.deepcopy(POLICY)
        for b in ('develop', 'main'):
            p['deploy']['services'][BE][b].pop('pm2_instances', None)
            p['deploy']['services'][BE][b].pop('pm2_max_memory', None)
        self.assertEqual([D.resolve(BE, b, p)['pm2_instances'] for b in ('develop', 'main')], [1, 2])

    def test_given_a_bad_instance_count_or_memory_then_resolve_refuses(self):
        for patch in ({'pm2_instances': 0}, {'pm2_instances': 99}, {'pm2_instances': '2'}, {'pm2_instances': True}, {'pm2_max_memory': '1;id'}, {'pm2_max_memory': '500'}):
            with self.assertRaises(SystemExit, msg=patch):
                D.resolve(BE, 'main', be_policy(main=patch))

    @staticmethod
    def jl(n, status='online', name='maintenance-prod'):
        return json.dumps([{'name': name, 'pid': 100 + i, 'pm2_env': {'status': status}} for i in range(n)])

    def test_given_the_running_instance_count_equals_the_wanted_then_the_plan_is_a_rolling_reload(self):
        self.assertEqual(D.pm2_plan(self.jl(2), 'maintenance-prod', 2), 'reload')

    def test_given_a_different_count_or_an_absent_or_a_broken_app_then_the_plan_is_delete_and_start(self):
        self.assertEqual(D.pm2_plan(self.jl(1), 'maintenance-prod', 2), 'start')
        self.assertEqual(D.pm2_plan(self.jl(3), 'maintenance-prod', 2), 'start')
        self.assertEqual(D.pm2_plan('[]', 'maintenance-prod', 2), 'start')
        self.assertEqual(D.pm2_plan(self.jl(2, 'errored'), 'maintenance-prod', 2), 'start')
        self.assertEqual(D.pm2_plan(self.jl(2, name='other'), 'maintenance-prod', 2), 'start')

    def test_given_the_workflow_then_activation_starts_with_the_policy_instances_and_memory_and_saves_the_list(self):
        run = step('Activate')['run']
        for needle in ('get pm2_instances', 'get pm2_max_memory', '--instances $inst', '--max-memory-restart $mem', 'pm2-plan', 'pm2 save'):
            self.assertIn(needle, run)

    def test_given_a_first_deploy_with_no_pm2_app_then_the_reload_check_still_accepts_new_pids(self):
        self.assertTrue(D.reload_ok([], self.jl(2), 'maintenance-prod'))


class CfPurge(unittest.TestCase):
    CFG = {'mode': 'live', 'cf_purge_urls': 'https://cdn.neonbee.app/x/assets/remoteEntry.js,https://cdn.neonbee.app/x/index.html'}
    SEC = {'CF_SAAS_ZONE_ID': 'zone1', 'CF_SAAS_API_TOKEN': 'tok1'}

    def run_purge(self, cfg=None, sec=None, http=None):
        calls, logs = [], []

        def fake(method, url, headers, body=None):
            calls.append((method, url, headers, body))
            return {'success': True}
        r = D.cf_purge(cfg or self.CFG, self.SEC if sec is None else sec, POLICY, http or fake, logs.append)
        return r, calls, logs

    def test_given_a_url_list_then_the_body_purges_those_files_and_all_means_everything(self):
        self.assertEqual(D.cf_purge_body('a,b'), {'files': ['a', 'b']})
        self.assertEqual(D.cf_purge_body('all'), {'purge_everything': True})

    def test_given_a_live_frontend_then_one_authenticated_post_purges_the_listed_urls(self):
        r, calls, logs = self.run_purge()
        self.assertEqual(r, 'purged')
        (method, url, headers, body), = calls
        self.assertEqual((method, url), ('POST', 'https://api.cloudflare.com/client/v4/zones/zone1/purge_cache'))
        self.assertEqual(headers, {'Authorization': 'Bearer tok1'})
        self.assertEqual(body, {'files': self.CFG['cf_purge_urls'].split(',')})
        self.assertNotIn('tok1', ' '.join(logs))

    def test_given_dry_run_then_nothing_is_called_and_the_body_is_only_printed(self):
        r, calls, logs = self.run_purge(dict(self.CFG, mode='dry-run'))
        self.assertEqual((r, calls), ('dry-run', []))
        self.assertIn('remoteEntry.js', ' '.join(logs))

    def test_given_no_urls_then_nothing_happens(self):
        self.assertEqual(self.run_purge(dict(self.CFG, cf_purge_urls=''))[:2], ('none', []))

    def test_given_no_credentials_then_it_skips_softly_like_the_old_step(self):
        r, calls, _ = self.run_purge(sec={})
        self.assertEqual((r, calls), ('no-credentials', []))

    def test_given_cloudflare_errors_then_the_step_is_soft_and_never_logs_the_token(self):
        def boom(*a, **k):
            raise OSError('tok1 leaked in message')
        r, _, logs = self.run_purge(http=boom)
        self.assertEqual(r, 'failed')
        self.assertNotIn('tok1', ' '.join(logs))
        self.assertEqual(self.run_purge(http=lambda *a, **k: {'success': False})[0], 'failed')

    def test_given_the_shipped_frontend_then_only_main_purges_like_the_old_prod_caller(self):
        self.assertIn('remoteEntry.js', D.resolve(FE, 'main', POLICY)['cf_purge_urls'])
        self.assertEqual(D.resolve(FE, 'develop', POLICY)['cf_purge_urls'], '')

    def test_given_a_dev_purge_in_policy_then_it_is_ignored_because_only_the_prod_workflow_purged(self):
        self.assertEqual(D.resolve(FE, 'develop', with_services(**{FE: {'develop': {'cf_purge_urls': 'all'}}}))['cf_purge_urls'], '')

    def test_given_a_url_with_a_space_or_quote_or_non_https_then_resolve_refuses(self):
        for bad in ('http://x/a', 'https://x/a b', 'https://x/a",\"b', 'all,https://x/a', "https://x/a'"):
            with self.assertRaises(SystemExit, msg=bad):
                D.resolve(FE, 'main', with_services(**{FE: {'main': {'cf_purge_urls': bad}}}))
        self.assertEqual(D.resolve(FE, 'main', with_services(**{FE: {'main': {'cf_purge_urls': 'all'}}}))['cf_purge_urls'], 'all')

    def test_given_the_workflow_then_the_purge_step_is_soft_gets_secrets_via_env_and_runs_for_frontends(self):
        st = step('Purge the Cloudflare cache')
        self.assertIs(st['continue-on-error'], True)
        self.assertEqual(mapped_secrets(st), D.needed_secrets(POLICY, 'cf'))
        self.assertNotIn('secrets.', st['run'])
        self.assertIn("kind == 'vite-mfe'", st['if'])


class SwaggerPublish(unittest.TestCase):
    CFG = {'mode': 'live', 'publish_swagger': True, 'pm2_name': 'maintenance-prod', 'port': 8058}
    SEC = {'PAT_TOKEN': 'pat1'}

    def run_pub(self, cfg=None, sec=None, fetch=None, http=None):
        calls, logs = [], []

        def fake(method, url, headers, body=None):
            calls.append((method, url, headers, body))
            return {'sha': 'old-sha'} if method == 'GET' else {}
        r = D.swagger_publish(cfg or self.CFG, self.SEC if sec is None else sec, POLICY, fetch or (lambda p: '{"openapi":"3"}' if p == '/api-docs-json' else ''), http or fake, logs.append)
        return r, calls, logs

    def test_given_a_live_backend_then_the_served_swagger_is_put_on_the_catalog_branch_with_the_old_sha(self):
        import base64
        r, calls, logs = self.run_pub()
        self.assertEqual(r, 'published')
        self.assertEqual([c[0] for c in calls], ['GET', 'PUT'])
        put = calls[1]
        self.assertEqual(put[1], 'https://api.github.com/repos/Neonbee-ai/so360-neura-be/contents/swagger-snapshots/maintenance-prod.json')
        self.assertEqual((put[3]['branch'], put[3]['sha']), ('catalog-snapshots', 'old-sha'))
        self.assertEqual(base64.b64decode(put[3]['content']).decode(), '{"openapi":"3"}')
        self.assertEqual(put[2]['Authorization'], 'Bearer pat1')
        self.assertNotIn('pat1', ' '.join(logs))

    def test_given_the_three_old_swagger_paths_then_they_are_probed_in_the_old_order(self):
        seen = []
        self.run_pub(fetch=lambda p: seen.append(p) or '')
        self.assertEqual(seen, ['/api-json', '/api-docs-json', '/docs-json'])

    def test_given_no_snapshot_yet_then_the_put_carries_no_sha(self):
        def http(method, url, headers, body=None):
            if method == 'GET':
                raise OSError('404')
            self.put = body
            return {}
        self.run_pub(http=http)
        self.assertNotIn('sha', self.put)

    def test_given_dry_run_or_not_opted_in_then_nothing_is_fetched_or_sent(self):
        for cfg, want in ((dict(self.CFG, mode='dry-run'), 'dry-run'), (dict(self.CFG, publish_swagger=False), 'none')):
            r, calls, _ = self.run_pub(cfg, fetch=lambda p: self.fail('fetched'))
            self.assertEqual((r, calls), (want, []))

    def test_given_no_token_or_no_swagger_or_an_error_then_the_step_is_soft(self):
        self.assertEqual(self.run_pub(sec={})[0], 'no-token')
        self.assertEqual(self.run_pub(fetch=lambda p: '<html>')[0], 'no-doc')

        def boom(*a, **k):
            raise OSError('pat1')
        r, _, logs = self.run_pub(http=boom)
        self.assertEqual(r, 'failed')
        self.assertNotIn('pat1', ' '.join(logs))

    def test_given_the_shipped_policy_then_swagger_is_published_on_main_only_for_the_opted_in_backend(self):
        self.assertTrue(D.resolve(BE, 'main', POLICY)['publish_swagger'])
        self.assertFalse(D.resolve(BE, 'develop', POLICY)['publish_swagger'])
        self.assertFalse(D.resolve(BE, 'main', with_services(**{BE: {'main': {'publish_swagger': False}}}))['publish_swagger'])
        self.assertFalse(D.resolve(BE, 'develop', with_services(**{BE: {'develop': {'publish_swagger': True}}}))['publish_swagger'])

    def test_given_the_workflow_then_the_swagger_step_is_soft_after_activation_and_the_token_is_a_policy_name_not_a_literal(self):
        names = [s.get('name', '') for s in deploy_steps()]
        st = step('Publish swagger')
        self.assertIs(st['continue-on-error'], True)
        self.assertGreater(names.index(st['name']), [n.startswith('Activate') for n in names].index(True))
        self.assertEqual(mapped_secrets(st), {POLICY['deploy']['swagger']['token_secret']})
        self.assertNotIn('secrets.', st['run'])
        self.assertNotIn('PAT_TOKEN', st['run'])


class QaStaging(unittest.TestCase):
    """qa/staging: modelled, manual dry-run only (not auto-dispatched), never live."""
    def qa_policy(self, **d):
        p = copy.deepcopy(POLICY)
        p['deploy']['central_branches'] = ['develop', 'qa', 'main']
        p['deploy'].update(d)
        return p

    def test_given_the_shipped_policy_then_qa_is_not_auto_dispatched_but_valid_for_a_manual_dry_run(self):
        d = POLICY['deploy']
        self.assertEqual(d['central_branches'], ['develop', 'main'])      # CI capacity: no automatic qa dry-run yet
        self.assertNotIn('qa', d['live_branches'])
        self.assertIsNone(D.plan(push(ref='refs/heads/qa'), POLICY))
        self.assertEqual(D.validate_inputs(BE, 'qa', SHA), [])           # manual workflow_dispatch qa dry-run

    def test_given_a_backend_on_qa_then_it_has_the_staging_port_dir_and_pm2_name_of_the_old_staging_deploy(self):
        c = D.resolve(BE, 'qa', self.qa_policy())
        self.assertEqual((c['port'], c['target_dir'], c['pm2_name'], c['env_target']),
                         (7058, '/github/neonbee-staging/so360-maintenance-be', 'maintenance-be-staging', 'staging'))

    def test_given_a_frontend_on_qa_then_it_has_the_staging_root_and_a_staging_env(self):
        c = D.resolve(FE, 'qa', self.qa_policy())
        self.assertIn('/staging', c['nginx_root'])
        self.assertNotEqual(c['nginx_root'], D.resolve(FE, 'develop', POLICY)['nginx_root'])
        self.assertIn('VITE_BASE_URL=https://staging', c['vite_env'])
        self.assertEqual(c['cf_purge_urls'], '')

    def test_given_every_backend_branch_then_ports_never_collide_across_dev_qa_prod(self):
        ports = [s[b]['port'] for s in POLICY['deploy']['services'].values() if s['kind'] == 'backend' for b in ('develop', 'qa', 'main')]
        self.assertEqual(len(ports), len(set(ports)))
        self.assertEqual([D.resolve(BE, b, self.qa_policy())['port'] // 1000 for b in ('develop', 'qa', 'main')], [6, 7, 8])

    def test_given_mode_live_and_qa_listed_as_live_branch_then_qa_is_still_dry_run(self):
        p = self.qa_policy(mode='live', live_repos=[BE], live_branches=['develop', 'qa'])
        p['deploy']['services'][BE]['old_deploy_disabled'] = True
        self.assertEqual((D.effective_mode(p, BE, 'develop'), D.effective_mode(p, BE, 'qa')), ('live', 'dry-run'))

    def test_given_the_workflow_then_qa_deploys_to_the_dev_staging_vm_not_the_prod_vm(self):
        # #247: the VM comes from the resolved server_ip_secret (one "Target VM" step, each allowed name mapped as
        # NBS_<NAME>); the default for develop and qa is SERVER_IP (dev/staging VM), only main defaults to PROD_SERVER_IP.
        import re
        self.assertEqual(re.findall(r"(?m)^\s+SERVER_IP: \$\{\{ (.*?) \}\}", WF), [])     # no step reads an IP secret by itself
        self.assertEqual(mapped_secrets(step('Target VM')), {'SERVER_IP', 'PROD_SERVER_IP', 'INTERNAL_TOOLS_VM', 'STOREFRONT_PROD_IP'})
        p = self.qa_policy(central_pilot=sorted(POLICY['deploy']['services']))
        for r in POLICY['deploy']['services']:      # every shipped service, every kind
            self.assertEqual([D.resolve(r, b, p)['server_ip_secret'] for b in ('develop', 'qa')], ['SERVER_IP', 'SERVER_IP'], r)
            self.assertNotEqual(D.resolve(r, 'main', p)['server_ip_secret'], 'SERVER_IP', r)

    def test_given_every_shipped_service_then_it_has_a_qa_entry(self):
        for r, s in POLICY['deploy']['services'].items():
            self.assertIn('qa', s, r)


BATCH3_DRY_RUN = (
    'so360-accounting-be', 'so360-accounting-fe', 'so360-chat-be', 'so360-chat-fe', 'so360-client-portal-pwa',
    'so360-connect-fe', 'so360-contentforge-be', 'so360-crm-fe', 'so360-dailystore-admin-fe', 'so360-documents-be',
    'so360-documents-fe', 'so360-flow-be', 'so360-flow-fe', 'so360-folio-be', 'so360-folio-fe', 'so360-forms-fe',
    'so360-fulfillment-fe', 'so360-inbox-fe', 'so360-inventory-be', 'so360-inventory-fe')


BATCH3_STILL_DRY = tuple(r for r in BATCH3_DRY_RUN if r not in BATCH5 + BATCH6 + BATCH7 + BATCH9 + BATCH11)   # batches 5-7, 9 and 11 went live on Dev; none of the 20 stays dry-run


class DryRunPilotBatch3(unittest.TestCase):
    """20 repos moved central_planned -> central_pilot: dispatchable as DRY-RUN only (not live, old deploy untouched)."""
    D_ = POLICY['deploy']

    def test_given_the_twenty_when_policy_is_read_then_each_is_a_pilot_and_no_longer_planned(self):
        # given the policy; when reading the lists; then the 20 are pilots, not planned, still modelled in services
        self.assertEqual(len(set(BATCH3_DRY_RUN)), 20)
        for r in BATCH3_DRY_RUN:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertNotIn(r, self.D_['central_planned'], r)
            self.assertIn(r, self.D_['services'], r)

    def test_given_the_twenty_when_a_push_lands_on_develop_then_it_is_dispatchable_as_dry_run(self):
        # given a push to develop; when planned; then a dry-run dispatch is produced and resolve accepts it
        for r in BATCH3_STILL_DRY:
            p = D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)
            self.assertIsNotNone(p, r)
            self.assertEqual(p['mode'], 'dry-run', r)
            self.assertEqual(D.resolve(r, 'develop', POLICY)['mode'], 'dry-run', r)

    def test_given_the_twenty_when_effective_mode_is_asked_then_dry_run_on_develop_main_and_qa(self):
        for r in BATCH3_STILL_DRY:
            for b in ('develop', 'main', 'qa'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_the_twenty_then_none_is_live_and_none_has_its_old_deploy_disabled(self):
        for r in BATCH3_STILL_DRY:
            self.assertNotIn(r, self.D_['live_repos'], r)
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)

    def test_given_the_live_pilots_then_they_are_unchanged_and_still_live_on_develop_only(self):
        self.assertEqual(sorted(self.D_['live_repos']), sorted(LIVE))
        for r in LIVE:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            self.assertEqual(D.effective_mode(POLICY, r, 'main'), 'dry-run', r)


BATCH4_DRY_RUN = (
    'so360-lumen-be', 'so360-maintenance-fe', 'so360-manufacturing-be', 'so360-manufacturing-fe', 'so360-marketing-be',
    'so360-marketing-fe', 'so360-neura-be', 'so360-neura-fe', 'so360-people-connect-be', 'so360-people-connect-fe',
    'so360-projects-be', 'so360-projects-fe', 'so360-sign-fe', 'so360-sign-public-fe', 'so360-signal-be', 'so360-sso-fe',
    'so360-subscription-be', 'so360-support-be', 'so360-support-fe', 'so360-timesheet-be')
BATCH4_STILL_DRY = tuple(r for r in BATCH4_DRY_RUN if r not in BATCH8 + BATCH9 + BATCH10 + BATCH11 + BATCH12)   # batches 8-12 went live on Dev; none of the 20 stays dry-run


class DryRunPilotBatch4(unittest.TestCase):
    """20 more repos moved central_planned -> central_pilot: dispatchable as DRY-RUN only (not live, old deploy untouched)."""
    D_ = POLICY['deploy']

    def test_given_the_twenty_when_policy_is_read_then_each_is_a_pilot_and_no_longer_planned(self):
        self.assertEqual(len(set(BATCH4_DRY_RUN)), 20)
        self.assertFalse(set(BATCH4_DRY_RUN) & set(BATCH3_DRY_RUN))
        for r in BATCH4_DRY_RUN:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertNotIn(r, self.D_['central_planned'], r)
            self.assertIn(r, self.D_['services'], r)

    def test_given_the_twenty_when_a_push_lands_on_develop_then_it_is_dispatchable_as_dry_run(self):
        for r in BATCH4_STILL_DRY:
            p = D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)
            self.assertIsNotNone(p, r)
            self.assertEqual(p['mode'], 'dry-run', r)
            self.assertEqual(D.resolve(r, 'develop', POLICY)['mode'], 'dry-run', r)

    def test_given_the_twenty_when_effective_mode_is_asked_then_dry_run_on_develop_main_and_qa(self):
        for r in BATCH4_STILL_DRY:
            for b in ('develop', 'main', 'qa'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_the_twenty_then_none_is_live_and_none_has_its_old_deploy_disabled(self):
        for r in BATCH4_STILL_DRY:
            self.assertNotIn(r, self.D_['live_repos'], r)
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)

    def test_given_the_live_set_then_it_is_unchanged_by_batch_four(self):
        self.assertEqual(sorted(self.D_['live_repos']), sorted(LIVE))
        self.assertFalse(set(BATCH4_STILL_DRY) & set(LIVE))


class LiveOnDevBatch5(unittest.TestCase):
    """Batch 5 (chat-be, chat-fe, accounting-fe, client-portal-pwa): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_five_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 5; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH5:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_five_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        for r in BATCH5:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_five_plans_live_only_on_develop(self):
        for r in BATCH5:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))

    def test_given_batch_five_live_then_every_other_pilot_is_unchanged(self):
        # given batches 5-7 live; then the other 4 batch-3 pilots, batch 4 and the planned repos stay dry-run with the old deploy on
        rest = [r for r in self.D_['central_pilot'] + self.D_['central_planned'] if r not in LIVE]
        self.assertTrue(rest)
        for r in rest:
            self.assertNotIn(r, self.D_['live_repos'], r)
            self.assertFalse(D.old_deploy_disabled(POLICY, r), r)
            for b in ('develop', 'main', 'qa'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))
        for r in BATCH2 + ('so360-help-fe', 'so360-maintenance-be'):
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            self.assertEqual(D.effective_mode(POLICY, r, 'main'), 'dry-run', r)


class LiveOnDevBatch6(unittest.TestCase):
    """Batch 6 (connect-fe, crm-fe, dailystore-admin-fe, documents-be): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_six_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 6; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH6:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_six_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 6; when the effective mode is asked; then live on develop only
        for r in BATCH6:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_six_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH6:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))


class LiveOnDevBatch7(unittest.TestCase):
    """Batch 7 (accounting-be, contentforge-be, documents-fe, flow-be, flow-fe, folio-be, folio-fe, forms-fe): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_seven_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 7; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH7:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_seven_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 7; when the effective mode is asked; then live on develop only
        for r in BATCH7:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_seven_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH7:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))


class LiveOnDevBatch8(unittest.TestCase):
    """Batch 8 (Phase 4 batch 1: projects-fe, maintenance-fe, manufacturing-fe, support-fe, sign-fe): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_eight_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 8; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH8:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_eight_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 8; when the effective mode is asked; then live on develop only
        for r in BATCH8:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_eight_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH8:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))

    def test_given_batch_eight_then_each_is_a_vite_mfe_with_the_dev_cdn_root_its_old_caller_used(self):
        # given batch 8; then the develop nginx root and base URL are the ones the old per-repo deploy.yml carried
        for r, d in (('so360-projects-fe', 'projects'), ('so360-maintenance-fe', 'maintenance'), ('so360-manufacturing-fe', 'manufacturing'),
                     ('so360-support-fe', 'support'), ('so360-sign-fe', 'sign')):
            s = self.D_['services'][r]
            self.assertEqual(s['kind'], 'vite-mfe', r)
            self.assertEqual(s['develop']['nginx_root'], '/var/www/dev-cdn.skyoffice360.com/html/' + d, r)
            self.assertIn('VITE_BASE_URL=https://dev-cdn.skyoffice360.com/%s/' % d, s['develop']['vite_env'], r)


class LiveOnDevBatch9(unittest.TestCase):
    """Batch 9 (Phase 4 batch 2: fulfillment-fe, inbox-fe, inventory-fe, neura-fe, people-connect-fe): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_nine_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 9; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH9:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_nine_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 9; when the effective mode is asked; then live on develop only
        for r in BATCH9:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_nine_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH9:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))

    def test_given_batch_nine_then_each_is_a_vite_mfe_with_the_dev_cdn_root_and_env_its_old_caller_used(self):
        # given batch 9; then the develop nginx root, base URL and API env are the ones the old per-repo deploy.yml carried
        for r, d, env in (('so360-fulfillment-fe', 'fulfillment', ('VITE_SO360_CORE_API=https://dev-api.skyoffice360.com/core', 'VITE_SO360_FULFILLMENT_API=https://dev-api.skyoffice360.com/fulfillment')),
                          ('so360-inbox-fe', 'inbox', ()),
                          ('so360-inventory-fe', 'inventory', ('VITE_SO360_CORE_API=https://dev-api.skyoffice360.com/core', 'VITE_SO360_INVENTORY_API=https://dev-api.skyoffice360.com/inventory')),
                          ('so360-neura-fe', 'neura', ('VITE_SO360_CORE_API=https://dev-api.skyoffice360.com/core', 'VITE_SO360_NEURA_API=https://dev-api.skyoffice360.com/neura')),
                          ('so360-people-connect-fe', 'people', ('VITE_SO360_CORE_API=https://dev-api.skyoffice360.com/core', 'VITE_SO360_PEOPLE_CONNECT_API=https://dev-api.skyoffice360.com/people'))):
            s = self.D_['services'][r]
            self.assertEqual(s['kind'], 'vite-mfe', r)
            self.assertIs(s['needs_shell_packages'], True, r)
            self.assertEqual(s['develop']['nginx_root'], '/var/www/dev-cdn.skyoffice360.com/html/' + d, r)
            self.assertIn('VITE_BASE_URL=https://dev-cdn.skyoffice360.com/%s/' % d, s['develop']['vite_env'], r)
            for line in env:
                self.assertIn(line, s['develop']['vite_env'].split('\n'), (r, line))


class LiveOnDevBatch10(unittest.TestCase):
    """Batch 10 (Phase 4 batch 3: marketing-fe, sign-public-fe, timesheet-be, people-connect-be): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_ten_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 10; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH10:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_ten_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 10; when the effective mode is asked; then live on develop only
        for r in BATCH10:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_ten_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH10:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))

    def test_given_the_two_frontends_then_root_base_url_and_env_are_the_ones_their_old_caller_used(self):
        # given marketing-fe (MFE, real @so360 packages) and sign-public-fe (standalone /s/ app, no @so360 packages)
        for r, root, base, shell, env in (
                ('so360-marketing-fe', '/var/www/dev-cdn.skyoffice360.com/html/marketing', 'https://dev-cdn.skyoffice360.com/marketing/', True,
                 ('VITE_SO360_CORE_API=https://dev-api.skyoffice360.com/core', 'VITE_MARKETING_API_URL=https://dev-api.skyoffice360.com/marketing')),
                ('so360-sign-public-fe', '/var/www/dev-cdn.skyoffice360.com/html/s', 'https://dev-cdn.skyoffice360.com/s/', False,
                 ('VITE_SO360_SIGN_API=https://dev-api.skyoffice360.com/sign',))):
            s = self.D_['services'][r]
            self.assertEqual(s['kind'], 'vite-mfe', r)
            self.assertIs(bool(s.get('needs_shell_packages')), shell, r)
            self.assertEqual(s['develop']['nginx_root'], root, r)
            lines = s['develop']['vite_env'].split('\n')
            self.assertIn('VITE_BASE_URL=' + base, lines, r)
            for line in env:
                self.assertIn(line, lines, (r, line))

    def test_given_the_two_backends_then_dir_port_pm2_and_health_are_the_ones_their_old_caller_used(self):
        # given timesheet-be and people-connect-be; then the develop values equal the old neonbee-deploy-backend inputs (single pm2 instance)
        for r, port in (('so360-timesheet-be', 6012), ('so360-people-connect-be', 6015)):
            s = self.D_['services'][r]
            self.assertEqual(s['kind'], 'backend', r)
            self.assertEqual(s['service_dir'], '/github/neonbee/' + r, r)
            self.assertEqual(s['health_path'], '/health', r)
            self.assertEqual(s['develop']['port'], port, r)
            self.assertEqual(s['develop']['pm2_instances'], 1, r)
            self.assertEqual(s['develop']['pm2_max_memory'], '400M', r)
            self.assertNotIn('pm2_name', s['develop'], r)


class LiveOnDevBatch11(unittest.TestCase):
    """Batch 11 (Phase 4 batch 4: inventory-be, manufacturing-be, marketing-be, neura-be, projects-be, signal-be, subscription-be, support-be, lumen-be): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_eleven_when_policy_is_read_then_each_is_a_live_pilot_with_its_old_deploy_disabled(self):
        # given the shipped policy; when reading batch 11; then each is a pilot, in live_repos, with old_deploy_disabled true
        for r in BATCH11:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_eleven_when_effective_mode_is_asked_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        # given batch 11; when the effective mode is asked; then live on develop only
        for r in BATCH11:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))

    def test_given_a_push_to_develop_main_or_qa_then_batch_eleven_plans_live_only_on_develop(self):
        # given a push; when planned; then live on develop, dry-run (or none) on main and qa
        for r in BATCH11:
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)
            for b in ('main', 'qa'):
                p = D.plan(push(repo=r, ref='refs/heads/' + b), POLICY)
                self.assertTrue(p is None or p['mode'] == 'dry-run', (r, b))

    def test_given_the_nine_backends_then_dir_port_pm2_and_health_are_the_ones_their_old_caller_used(self):
        # given batch 11; then the develop values equal the old neonbee-deploy-backend inputs (single pm2 instance, default 400M, no pm2_name)
        for r, port in (('so360-inventory-be', 6006), ('so360-manufacturing-be', 6034), ('so360-marketing-be', 6056), ('so360-neura-be', 6018),
                        ('so360-projects-be', 6010), ('so360-signal-be', 6049), ('so360-subscription-be', 6026), ('so360-support-be', 6033), ('so360-lumen-be', 6054)):
            s = self.D_['services'][r]
            self.assertEqual(s['kind'], 'backend', r)
            self.assertEqual(s['service_dir'], '/github/neonbee/' + r, r)
            self.assertEqual(s['health_path'], '/health', r)
            self.assertEqual(s['develop']['port'], port, r)
            self.assertEqual(s['develop']['pm2_instances'], 1, r)
            self.assertEqual(s['develop']['pm2_max_memory'], '400M', r)
            self.assertNotIn('pm2_name', s['develop'], r)

    def test_given_the_worker_and_scheduler_flags_then_develop_env_keeps_the_old_caller_lines(self):
        # given the in-process workers/schedulers the old develop callers switched on; then the central develop env carries the same lines
        for r, line in (('so360-marketing-be', 'MARKETING_WORKER_ENABLED=true'), ('so360-signal-be', 'SIGNAL_WORKERS_ENABLED=true'),
                        ('so360-signal-be', 'SIGNAL_EVENT_CONSUMER_DISABLED=true'), ('so360-signal-be', 'SIGNAL_V2_MODE=shadow'),
                        ('so360-subscription-be', 'NB_SCHEDULER_DB_LOCK=true'), ('so360-subscription-be', 'NB_SHARED_CACHE_PG=true'),
                        ('so360-projects-be', 'PROJECTS_ROW_SCOPE_ENABLED=true'), ('so360-neura-be', 'MCP_GATEWAY_ENABLED=true')):
            self.assertIn(line, self.D_['services'][r]['develop']['extra_env'].split('\n'), (r, line))

    def test_given_neura_then_its_own_ai_keys_come_from_the_mapped_devops_secrets(self):
        # given neura-be; then GEMINI/OPENAI are written from its own devops secrets on develop (never the shared contentforge/lumen values)
        self.assertEqual(self.D_['services']['so360-neura-be']['develop']['env_secret_map'],
                         {'GEMINI_API_KEY': 'NEURA_GEMINI_API_KEY', 'OPENAI_API_KEY': 'NEURA_OPENAI_API_KEY'})

    def test_given_inventory_then_the_accounting_key_and_vendor_bank_key_are_written(self):
        # given inventory-be (GRN/stock postings carry ACCOUNTING_INTERNAL_KEY; VENDOR_BANK_ENC_KEY is inventory's own value)
        for n in ('ACCOUNTING_INTERNAL_KEY', 'VENDOR_BANK_ENC_KEY'):
            self.assertIn(n, self.D_['services']['so360-inventory-be']['extra_env_secrets'], n)


class TestShipJobKnownHostsIsPerJob(unittest.TestCase):
    """Phase 6 review: the long-lived deploy runner must not accumulate host keys in ~/.ssh/known_hosts (a VM rebuild
    would then fail with 'host identification changed')."""

    @classmethod
    def setUpClass(cls):
        import os, yaml
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cls.text = open(os.path.join(root, '.github', 'workflows', 'deploy.yml')).read()
        steps = yaml.safe_load(cls.text)['jobs']['deploy']['steps']
        cls.agent = next(s for s in steps if s.get('name') == 'SSH agent')

    def test_given_the_ship_job_when_host_keys_are_scanned_then_none_go_to_the_home_known_hosts(self):
        self.assertNotIn('~/.ssh/known_hosts', self.text)
        self.assertIn('ssh-keyscan -H "$SERVER_IP" >> "$RUNNER_TEMP/known_hosts"', self.text)

    def test_given_the_ssh_agent_step_then_an_ssh_shim_pins_the_per_job_file_for_ssh_and_rsync(self):
        run = self.agent['run']
        self.assertIn('UserKnownHostsFile="%s/known_hosts"', run)
        self.assertIn('>> "$GITHUB_PATH"', run)      # rsync -e defaults to ssh from PATH, so it uses the shim too

    def test_given_the_shim_then_it_is_installed_before_the_first_keyscan(self):
        self.assertLess(self.text.index('nb-ssh-bin'), self.text.index('ssh-keyscan -H'))


class LiveOnDevBatch12(unittest.TestCase):
    """Batch 12 (Phase 4 last repo: sso-fe): live on Dev (develop) only through the central deploy."""
    D_ = POLICY['deploy']

    def test_given_batch_twelve_then_it_is_a_live_pilot_with_its_old_deploy_disabled(self):
        for r in BATCH12:
            self.assertIn(r, self.D_['central_pilot'], r)
            self.assertIn(r, self.D_['live_repos'], r)
            self.assertIs(self.D_['services'][r]['old_deploy_disabled'], True, r)
            self.assertTrue(D.old_deploy_disabled(POLICY, r), r)

    def test_given_batch_twelve_then_live_on_develop_and_dry_run_on_qa_and_main(self):
        for r in BATCH12:
            self.assertEqual(D.effective_mode(POLICY, r, 'develop'), 'live', r)
            for b in ('qa', 'main'):
                self.assertEqual(D.effective_mode(POLICY, r, b), 'dry-run', (r, b))
            self.assertEqual(D.plan(push(repo=r, ref='refs/heads/develop'), POLICY)['mode'], 'live', r)

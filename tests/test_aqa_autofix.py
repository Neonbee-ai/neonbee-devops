"""BDD tests for the AQA auto-fix tiers, plan, caps and workflow contract (Pulse c37bea05). No network."""
import io, json, os, re, sys, tarfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'autofix')); sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import tiers as T  # noqa: E402
import autofix as F  # noqa: E402
import nbci_aqa as A  # noqa: E402

TO = "TimeoutError: locator.waitFor: Timeout 20000ms exceeded.\nCall log:\n  - waiting for getByRole('heading', { name: /invoices/i }).first() to be visible\n"
URL = 'https://dev-dashboard.skyoffice360.com/accounting/invoices'
BUG = {'title': 'Voiding an invoice posts a ledger reversal and reduces AR', 'verdict': 'bug', 'error': 'AqaAssertion: Invoice is not marked Void', 'url': URL, 'src': 'd57a8413'}
CREDS = {'title': 'Fresh tenant invoice list shows an empty state', 'verdict': 'infra', 'error': 'TimeoutError: login fresh-admin failed: no credentials configured'}
DRIFT = {'title': 'Admin can delete a draft invoice after confirmation', 'verdict': 'infra', 'error': TO, 'url': URL}
DENIED = dict(DRIFT, pageText='E2E Growth / Accounting Access Denied You don\'t have the required permissions to access this page.')
RBAC = {'title': 'Granting edit alone leaves delete off for a role', 'verdict': 'bug', 'error': 'AqaAssertion: No separate invoice delete permission toggle', 'url': URL}
PAYLOAD = {'repo': 'so360-accounting-be', 'sha': '9b4325bbfaa8e5b17dff267fa3734f58ad48bfa2', 'env': 'dev', 'evidence': 'gs://b/replay/dev/9b4325bb', 'tasks': ['d57a8413'],
           'cases': [BUG, CREDS, DRIFT, RBAC, {'title': 'ok', 'verdict': 'pass'}]}


def wf():
    return open(os.path.join(ROOT, '.github', 'workflows', 'aqa-autofix.yml')).read()


class Tiers(unittest.TestCase):
    def test_given_an_assertion_failure_on_a_loaded_page_then_it_is_a_product_bug(self):
        self.assertEqual(T.tier(BUG)[0], 'product')

    def test_given_login_with_no_credentials_configured_then_it_is_infra(self):
        self.assertEqual(T.tier(CREDS)[0], 'infra')

    def test_given_a_locator_timeout_on_a_loaded_app_page_then_it_is_a_spec_error(self):
        self.assertEqual(T.tier(DRIFT)[0], 'spec')

    def test_given_the_same_timeout_but_the_page_says_access_denied_then_it_is_infra_test_data(self):
        self.assertEqual(T.tier(DENIED), ('infra', 'infra: Access Denied'))

    def test_given_a_locator_timeout_on_the_login_page_then_it_is_infra(self):
        self.assertEqual(T.tier(dict(DRIFT, url='https://dev-dashboard.skyoffice360.com/login'))[0], 'infra')

    def test_given_an_rbac_permission_bug_then_a_human_handles_it(self):
        self.assertEqual(T.tier(RBAC)[0], 'human')

    def test_given_a_tenant_isolation_bug_then_a_human_handles_it(self):
        self.assertEqual(T.tier({'title': 'Starter tenant cannot see growth invoices', 'verdict': 'bug', 'error': 'AqaAssertion: x'})[0], 'human')

    def test_given_a_source_task_tagged_p0_or_security_then_even_a_plain_bug_is_human(self):
        self.assertEqual(T.tier(BUG, {'tags': ['P0']})[0], 'human')
        self.assertEqual(T.tier(BUG, {'tags': ['Security']})[0], 'human')
        self.assertEqual(T.tier(BUG, {'priority': 'Critical'})[0], 'human')

    def test_given_a_fix_that_would_touch_a_migration_then_it_is_human(self):
        self.assertEqual(T.tier(BUG, None, ['database/migrations/x.sql'])[0], 'human')

    def test_given_a_quarantined_case_needing_a_persona_then_infra_else_skip(self):
        self.assertEqual(T.tier({'title': 't', 'verdict': 'quarantined', 'reason': 'fixme: needs a growth QA user on custom role x'})[0], 'infra')
        self.assertEqual(T.tier({'title': 't', 'verdict': 'quarantined'})[0], 'skip')

    def test_given_a_kit_crash_or_spec_error_verdict_then_spec(self):
        self.assertEqual(T.tier({'title': 't', 'verdict': 'bug', 'error': 'TypeError: x is not a function'})[0], 'spec')
        self.assertEqual(T.tier({'title': 't', 'verdict': 'spec-error', 'error': 'whatever'})[0], 'spec')

    def test_given_cloudflare_blocked_then_infra(self):
        self.assertEqual(T.tier({'title': 't', 'verdict': 'infra', 'blockedByCf': True})[0], 'infra')

    def test_given_pass_or_flaky_then_skipped(self):
        self.assertEqual([T.tier({'verdict': v})[0] for v in ('pass', 'flaky')], ['skip', 'skip'])

    def test_given_an_app_5xx_bug_then_product_and_an_unmatched_row_is_unknown(self):
        self.assertEqual(T.tier({'title': 't', 'verdict': 'bug', 'error': 'HTTP 502 from /v1/x'})[0], 'product')
        self.assertEqual(T.tier({'title': 't', 'verdict': 'fail', 'error': 'odd'})[0], 'unknown')


class Plan(unittest.TestCase):
    def test_given_the_switch_off_when_planned_then_classified_but_no_agent_runs(self):
        p = F.build_plan(PAYLOAD, mode='off', allowed_runs=6)
        self.assertEqual((list(p['product']), len(p['kit']), len(p['human'])), (['so360-accounting-be'], 2, 1))
        self.assertEqual((p['run_product'], p['run_kit']), ([], False))
        self.assertIn('switch off: no agent runs', p['held'])

    def test_given_the_switch_on_when_planned_then_one_product_repo_and_one_kit_agent_run(self):
        p = F.build_plan(PAYLOAD, bugs={F.norm(BUG['title']): '8596b7ba'}, mode='on', allowed_runs=6)
        self.assertEqual((p['run_product'], p['run_kit']), (['so360-accounting-be'], True))
        self.assertEqual((p['product']['so360-accounting-be'][0]['bug'], p['product']['so360-accounting-be'][0]['attempt']), ('8596b7ba', 1))

    def test_given_dry_mode_then_nothing_runs(self):
        p = F.build_plan(PAYLOAD, mode='dry', allowed_runs=6)
        self.assertEqual((p['run_product'], p['run_kit']), ([], False))

    def test_given_two_earlier_attempts_for_a_case_then_the_third_goes_to_a_human(self):
        key = F.case_key(BUG['title'])
        prs = [{'labels': [{'name': 'aqa-autofix'}], 'body': 'aqa-autofix-case: ' + key}] * 2
        p = F.build_plan(PAYLOAD, prs_by_repo={'so360-accounting-be': prs}, mode='on', allowed_runs=6)
        self.assertEqual(p['product'], {}); self.assertTrue(any('2 auto-fix attempts' in x['why'] for x in p['human']))

    def test_given_one_earlier_attempt_then_this_is_attempt_two(self):
        prs = [{'labels': [{'name': 'aqa-autofix'}], 'body': 'aqa-autofix-case: ' + F.case_key(BUG['title'])}]
        self.assertEqual(F.build_plan(PAYLOAD, prs_by_repo={'so360-accounting-be': prs}, mode='on')['product']['so360-accounting-be'][0]['attempt'], 2)

    def test_given_the_daily_cap_used_up_then_no_agent_runs(self):
        p = F.build_plan(PAYLOAD, mode='on', allowed_runs=0)
        self.assertEqual((p['run_product'], p['run_kit']), ([], False)); self.assertTrue(any('daily $ cap' in h for h in p['held']))

    def test_given_a_prod_run_then_classification_only(self):
        p = F.build_plan(dict(PAYLOAD, env='prod'), mode='on', allowed_runs=6)
        self.assertEqual((p['run_product'], p['run_kit']), ([], False))

    def test_given_a_case_naming_a_real_tenant_then_it_is_never_automated(self):
        p = F.build_plan(dict(PAYLOAD, cases=[dict(BUG, error='AqaAssertion: ABC Org invoice missing')]), mode='on', allowed_runs=6)
        self.assertEqual((p['product'], p['human'][0]['tier']), ({}, 'human'))

    def test_given_the_daily_usd_and_per_run_cost_then_runs_allowed_is_the_floor(self):
        self.assertEqual((F.runs_allowed(30, 8.2), F.runs_allowed(5, 8.2), F.runs_allowed(30, 0)), (3, 0, 0))

    def test_given_switch_values_then_only_on_and_dry_are_recognised(self):
        self.assertEqual([F.switch(v) for v in ('on', ' DRY ', 'off', '', None, 'yes')], ['on', 'dry', 'off', 'off', 'off', 'off'])

    def test_given_pulse_subtasks_text_then_open_aqa_bugs_map_by_title(self):
        txt = ('[not_started] · 8596b7ba · [AQA] Voiding an invoice posts a ledger reversal and reduces AR aqa:feec48c63d · High · tags:aqa-bug\n'
               '[done] · 11111111 · [AQA] Old one aqa:aaaaaaaaaa · High\n[in_progress] · 22222222 · Not an AQA bug')
        self.assertEqual(F.bug_ids(txt), {F.norm(BUG['title']): '8596b7ba'})

    def test_given_json_or_dash_list_subtasks_then_bugs_still_map(self):
        j = json.dumps([{'id': '8596b7ba-0000-0000-0000-000000000000', 'title': '[AQA] ' + BUG['title'] + ' aqa:feec48c63d', 'status': 'not_started'},
                        {'id': '11111111', 'title': '[AQA] x aqa:aaaaaaaaaa', 'status': 'done'}])
        self.assertEqual(F.bug_ids(j), {F.norm(BUG['title']): '8596b7ba'})
        self.assertEqual(F.bug_ids('- [ready] 8596b7ba-0000-0000-0000-000000000000 — [AQA] %s aqa:feec48c63d (High)' % BUG['title']), {F.norm(BUG['title']): '8596b7ba'})

    def test_given_haiku_answers_then_unknown_rows_move_but_never_to_product(self):
        p = {'kit': [], 'human': [], 'unknown': [{'title': 'a'}, {'title': 'b'}, {'title': 'c'}]}
        F.apply_haiku(p, {'a': 'spec', 'b': 'product'})
        self.assertEqual(([x['title'] for x in p['kit']], [x['title'] for x in p['human']], p['unknown']), (['a'], ['b', 'c'], []))

    def test_given_a_plan_then_the_pr_body_links_evidence_keys_and_pulse_trailers(self):
        p = F.build_plan(PAYLOAD, bugs={F.norm(BUG['title']): '8596b7ba'}, mode='on', allowed_runs=6)
        f = os.path.join(os.environ.get('TMPDIR', '/tmp'), 'af-plan-test.json'); json.dump(p, open(f, 'w'))
        out = io.StringIO(); so = sys.stdout; sys.stdout = out
        try: F.cmd_body(f, 'so360-accounting-be')
        finally: sys.stdout = so
        b = out.getvalue()
        for s in ('gs://b/replay/dev/9b4325bb/result.json', 'aqa-autofix-case: ' + F.case_key(BUG['title']), 'Pulse: 8596b7ba', 'Pulse: d57a8413', 'Never auto-merged'):
            self.assertIn(s, b)
        self.assertNotRegex(b, re.compile(r'claude|anthropic|co-authored', re.I))


class ControllerPayload(unittest.TestCase):
    RUN = {'repo': 'so360-accounting-be', 'sha': 'a' * 40, 'env': 'dev', 'evidence': 'gs://b/e', 'tasks': ['d57a8413']}
    SUM = {'summary': [{'id': 'd57a8413', 'cases': [BUG, {'title': 'p', 'verdict': 'pass'}, dict(DRIFT, error='x' * 900)]}]}

    def test_given_a_red_dev_result_then_the_payload_carries_only_failed_cases_trimmed(self):
        p = A.autofix_payload(self.RUN, {'exit': 1, 'bug': 1}, self.SUM)
        self.assertEqual([c['title'] for c in p['cases']], [BUG['title'], DRIFT['title']])
        self.assertEqual((len(p['cases'][1]['error']), p['cases'][1]['src'], p['env']), (300, 'd57a8413', 'dev'))

    def test_given_a_green_or_prod_result_then_no_dispatch(self):
        self.assertIsNone(A.autofix_payload(self.RUN, {'exit': 0, 'bug': 0, 'infra': 0}, self.SUM))
        self.assertIsNone(A.autofix_payload(dict(self.RUN, env='prod'), {'exit': 1, 'bug': 1}, self.SUM))
        self.assertIsNone(A.autofix_payload(self.RUN, None, self.SUM))

    def test_given_a_huge_summary_then_the_payload_stays_under_the_byte_cap(self):
        big = {'summary': [{'id': 'x', 'cases': [dict(BUG, title='t%d' % i, error='e' * 300) for i in range(200)]}]}
        p = A.autofix_payload(self.RUN, {'exit': 1, 'bug': 200}, big, max_bytes=20000)
        self.assertLessEqual(len(json.dumps(p)), 20000); self.assertGreater(len(p['cases']), 0)

    def test_given_an_evidence_tgz_then_summary_json_is_read_and_garbage_gives_empty(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as t:
            data = json.dumps(self.SUM).encode(); ti = tarfile.TarInfo('./out/summary.json'); ti.size = len(data); t.addfile(ti, io.BytesIO(data))
        self.assertEqual(A.summary_from_tgz(buf.getvalue()), self.SUM)
        self.assertEqual(A.summary_from_tgz(b'not a tgz'), {})


class WorkflowContract(unittest.TestCase):
    def test_given_the_workflow_then_it_runs_only_on_nbci_cloud_runners(self):
        w = wf(); self.assertNotIn('ubuntu-latest', w); self.assertNotIn('macmini', w.lower())
        self.assertEqual(len(re.findall(r'runs-on: \[self-hosted, runner-vm\]', w)), 2)   # agent jobs: nbci Spot VMs
        self.assertEqual(len(re.findall(r'runs-on: \[self-hosted, nb-route\]', w)), 2)     # plan + human: contabo-ci-* / route-only slot, never the controller
        self.assertNotIn('nb-ctl', w)
        self.assertNotIn('NB_CI_MODE', w)

    def test_given_the_workflow_then_the_switch_defaults_off_and_caps_are_set(self):
        w = wf()
        self.assertIn("AQA_AUTOFIX: ${{ vars.AQA_AUTOFIX || 'off' }}", w)
        self.assertIn('--max-budget-usd "$AQA_AUTOFIX_PRODUCT_USD"', w); self.assertIn('--max-budget-usd "$AQA_AUTOFIX_KIT_USD"', w); self.assertIn('AQA_AUTOFIX_DAILY_USD', w)

    def test_given_product_prs_then_they_are_drafts_to_develop_and_never_merged(self):
        w = wf()
        self.assertIn('--draft --base develop', w); self.assertNotRegex(w, r'gh pr merge|--admin|base main --head "\$br" --title "fix\(aqa-autofix\)')

    def test_given_the_agents_then_models_are_opus_for_product_and_sonnet_for_the_kit(self):
        w = wf(); self.assertIn('--model opus', w); self.assertIn('--model sonnet', w)
        self.assertIn("'--model', 'haiku'", open(os.path.join(ROOT, 'runner', 'autofix', 'autofix.py')).read())

    def test_given_agent_output_then_guards_block_migrations_and_files_outside_the_kit(self):
        w = wf(); self.assertIn('fix touches migrations/SQL/workflows/env: human only', w); self.assertIn('kit agent touched files outside the kit', w)

    def test_given_the_kit_guard_step_then_node_tests_use_a_glob_and_cannot_abort_the_pr(self):
        w = wf(); step = w[w.index('Guard + PR to neonbee-qa'):]
        self.assertNotRegex(step, r'node --test aqa/(\s|$)'); self.assertIn('node --test aqa/*.test.mjs', step)
        self.assertRegex(step, r'node --test aqa/\*\.test\.mjs[^\n]*\|\| echo')
        self.assertNotIn('node --test aqa/ ', open(os.path.join(ROOT, 'runner', 'autofix', 'prompts', 'kit.md')).read())

    def test_given_the_kit_result_file_outside_the_checkout_then_write_rule_uses_the_double_slash_absolute_form(self):
        w = wf(); self.assertIn('"Write(/$RESULT_FILE)"', w); self.assertNotIn('"Write($RESULT_FILE)"', w)

    def test_given_the_api_key_then_it_is_only_passed_as_a_secret_env(self):
        w = wf(); self.assertEqual(w.count('secrets.AQA_AUTOFIX_ANTHROPIC_KEY'), 3); self.assertNotRegex(w, r'echo .*ANTHROPIC')


if __name__ == '__main__':
    unittest.main()

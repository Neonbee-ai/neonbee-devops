"""BDD specs for the db-health job (infra/db-health, .github/workflows/db-health.yml). No network, no AWS: a fake Supabase
answers the exporter's real SQL from a list of log rows, and a fake S3 is a dict."""
import datetime as dt, gzip, http.server, json, os, re, subprocess, sys, tempfile, textwrap, threading, unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'infra', 'db-health'))
import advisor_check as adv
import export_logs as ex
import supabase_api as api

WF = open(os.path.join(ROOT, '.github', 'workflows', 'db-health.yml'), encoding='utf-8').read()
UTC = dt.timezone.utc
NOW = dt.datetime(2027, 1, 10, 12, 20, tzinfo=UTC)          # last closed + settled hour: 09
HOUR = ex.H
CFG = dict(api.load('config.json')['export'], first_run_h=3, page_rows=10)


def at(text):
    return dt.datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)


class FakeSupabase:
    def __init__(self, rows=()):
        self.rows, self.queries, self.hide, self.cap = list(rows), [], set(), 1000

    def add(self, source, when, n=1, step_ms=1000, **attrs):
        for i in range(n):
            t = when + dt.timedelta(milliseconds=step_ms * i)
            self.rows.append((source, t, 'id-%06d' % len(self.rows), attrs.get('msg', 'm'), attrs.get('attrs', {'k': 'v'})))

    def logs(self, ref, sql, start, end):
        self.queries.append(sql)
        lo, hi = [dt.datetime.strptime(x, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC) for x in (start, end)]
        assert dt.timedelta(0) < hi - lo <= dt.timedelta(hours=24), 'window over 24 h'
        a, b = [dt.datetime.strptime(x, '%Y-%m-%d %H:%M:%S.%f').replace(tzinfo=UTC) for x in re.findall(r"toDateTime64\('([^']+)'", sql)]
        src = re.search(r"source (?:=|in) \(?((?:'\w+'(?:, )?)+)", sql).group(1).replace("'", '').split(', ')
        hit = sorted((r for r in self.rows if r[0] in src and a <= r[1] < b and lo <= r[1] < hi), key=lambda r: (r[1], r[2]))
        if 'uniqExact' in sql:
            seen = {}
            for r in hit:
                seen.setdefault((r[0], r[1].strftime('%Y-%m-%d %H:00:00')), set()).add(r[2])
            return [{'source': s, 'h': h, 'n': len(v)} for (s, h), v in seen.items()]
        if 'toStartOfInterval' in sql:
            n = {}
            for r in hit:
                t = r[1].replace(second=r[1].second // 5 * 5, microsecond=0).strftime('%Y-%m-%d %H:%M:%S')
                n[t] = n.get(t, 0) + 1
            return [{'b': t, 'n': c} for t, c in sorted(n.items())]
        limit = min(int(re.search(r'limit (\d+)$', sql).group(1)), self.cap)
        return [{'id': r[2], 'ts': r[1].strftime('%Y-%m-%d %H:%M:%S.%f000'), 'msg': r[3], 'attrs': r[4]}
                for r in hit if r[2] not in self.hide][:limit]


class FakeS3:
    def __init__(self):
        self.objects, self.puts = {}, []

    def keys(self, prefix):
        return [k for k in self.objects if k.startswith(prefix)]

    def read(self, key):
        return self.objects[key]

    def put(self, path, key):
        with open(path, 'rb') as f:
            self.objects[key] = f.read()
        self.puts.append(key)


class ExportCase(unittest.TestCase):
    def setUp(self):
        self.sb, self.s3 = FakeSupabase(), FakeS3()
        mock.patch('builtins.print').start()
        self.addCleanup(mock.patch.stopall)

    def export(self, now=NOW, never_empty=(), known=(), stop_at=1, clock=lambda: 0, **cfg):
        with tempfile.TemporaryDirectory() as work:
            x = ex.Exporter(self.sb, self.s3, 'prod', 'ref', list(never_empty), dict(CFG, **cfg), 2, now, work, '1', known, clock)
            return x.run(stop_at)

    def ids(self, source, hour):
        k = 'observe/logs/prod/%s/2027/01/%s.ndjson.gz' % (source, hour)
        return [json.loads(x)['id'] for x in gzip.decompress(self.s3.objects[k]).splitlines()]

    def done(self):
        return sorted(k[-10:-5] for k in self.s3.objects if '/_done/' in k)


class GivenAnEmptyPrefix(ExportCase):
    def test_when_the_job_runs_then_it_writes_the_last_closed_hours_and_marks_each_done(self):
        self.sb.add('edge_logs', at('2027-01-10 08:00:00'), 4)
        self.sb.add('auth_logs', at('2027-01-10 09:59:59'))
        self.sb.add('edge_logs', at('2027-01-10 10:00:00'))          # hour 10 closed only 1 h 20 ago
        problems, notes = self.export()
        self.assertEqual(problems, [])
        self.assertEqual(self.done(), ['10/07', '10/08', '10/09'])
        self.assertEqual(len(self.ids('edge_logs', '10/08')), 4)
        self.assertEqual(len(self.ids('auth_logs', '10/09')), 1)

    def test_when_an_hour_holds_far_more_than_a_page_then_every_row_is_exported_once(self):
        self.sb.add('edge_logs', at('2027-01-10 09:00:00'), 57, step_ms=9000)      # spread
        self.sb.add('edge_logs', at('2027-01-10 09:30:00'), 45, step_ms=20)        # a burst above a page inside one 5 s bucket
        self.assertEqual(self.export()[0], [])
        got = self.ids('edge_logs', '10/09')
        self.assertEqual(sorted(got), sorted(r[2] for r in self.sb.rows))
        self.assertEqual(len(got), len(set(got)))

    def test_when_supabase_returns_the_same_line_twice_then_the_file_has_it_once(self):
        self.sb.add('edge_logs', at('2027-01-10 09:00:00'), 3)
        self.sb.rows.append(self.sb.rows[0])
        self.assertEqual(self.export()[0], [])
        self.assertEqual(len(self.ids('edge_logs', '10/09')), 3)


class GivenAnEarlierRun(ExportCase):
    def setUp(self):
        super().setUp()
        for h in range(7, 10):
            self.sb.add('edge_logs', at('2027-01-10 %02d:10:00' % h), 5)
        self.export()
        self.before = dict(self.s3.objects)
        self.s3.puts.clear()

    def test_when_it_runs_again_then_nothing_is_written(self):
        self.assertEqual(self.export()[0], [])
        self.assertEqual(self.s3.puts, [])
        self.assertEqual(self.s3.objects, self.before)

    def test_when_a_run_died_before_the_done_marker_then_the_hour_is_written_again_to_the_same_key(self):
        del self.s3.objects['observe/logs/prod/_done/2027/01/10/08.json']
        self.assertEqual(self.export()[0], [])
        self.assertEqual(self.s3.objects, self.before)                # same keys, same bytes, no second copy

    def test_when_late_lines_arrive_then_only_that_hour_is_rewritten_with_all_rows(self):
        self.sb.add('edge_logs', at('2027-01-10 08:59:00'))
        self.assertEqual(self.export()[0], [])
        self.assertEqual([k for k in self.s3.puts if 'edge_logs' in k], ['observe/logs/prod/edge_logs/2027/01/10/08.ndjson.gz'])
        self.assertEqual(len(self.ids('edge_logs', '10/08')), 6)

    def test_when_supabase_has_dropped_old_lines_then_a_full_file_is_not_replaced_by_a_smaller_one(self):
        self.sb.rows = self.sb.rows[7:]
        self.assertEqual(self.export()[0], [])
        self.assertEqual(self.s3.objects, self.before)

    def test_when_runs_were_skipped_for_two_days_then_the_next_one_fills_every_hour(self):
        problems, _ = self.export(now=NOW + HOUR * 48)
        self.assertEqual(problems, [])
        self.assertEqual(len(self.done()), 3 + 48)


class GivenAGap(ExportCase):
    def test_when_fewer_rows_come_back_than_counted_then_the_hour_is_not_marked_done_and_the_run_fails(self):
        self.sb.add('edge_logs', at('2027-01-10 08:00:00'), 5)
        self.sb.hide = {self.sb.rows[2][2]}
        problems, _ = self.export()
        self.assertEqual(self.done(), ['10/07', '10/09'])             # the other hours still go through
        self.assertRegex(problems[0], r'1 hour\(s\) could not be exported: 2027-01-10T08.*got 4 of 5')

    def test_when_the_server_cuts_pages_shorter_than_asked_then_the_run_fails(self):
        self.sb.add('edge_logs', at('2027-01-10 08:00:00'), 8)
        self.sb.cap = 5
        self.assertRegex(self.export()[0][0], 'got 5 of 8')

    def test_when_a_source_that_is_never_empty_has_no_rows_then_the_run_fails(self):
        problems, _ = self.export(never_empty=['edge_logs'])
        self.assertEqual(self.done(), [])
        self.assertIn('no edge_logs for this hour', problems[0])

    def test_when_a_missing_hour_is_older_than_supabase_keeps_then_every_run_fails_until_it_is_accepted(self):
        self.export()
        later = NOW + HOUR * 200
        for _ in range(2):
            problems, _ = self.export(now=later)
            self.assertRegex(problems[0], r'GAP, 59 hour\(s\) are lost.*2027-01-10T10\.\.2027-01-12T20')
        lost = [ex.hour_id(at('2027-01-10 10:00:00') + HOUR * i) for i in range(59)]
        self.assertEqual(self.export(now=later, known=lost)[0], [])

    def test_when_time_runs_out_then_recent_hours_wait_but_hours_over_a_day_old_fail(self):
        self.export()
        problems, notes = self.export(now=NOW + HOUR * 5, clock=lambda: 9)
        self.assertEqual(problems, [])
        self.assertIn('5 left for the next run', notes[-1])
        problems, _ = self.export(now=NOW + HOUR * 30, clock=lambda: 9)
        self.assertRegex(problems[0], r'export is behind, 6 hour\(s\) older than 24 h')


class GivenTheAwsCli(unittest.TestCase):
    """The real S3 class against a stub `aws` on PATH that stores objects as files."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        stub = os.path.join(self.dir, 'aws')
        with open(stub, 'w') as f:
            f.write("""#!/bin/bash
name() { printf '%s' "${1#s3://b/}" | tr / _; }
case "$1 $2" in
  "s3 cp") [ -z "$STUB_DENY" ] || { echo AccessDenied >&2; exit 1; }
           if [ "$4" = - ]; then cat "$STUB_DIR/$(name "$3")"; else cp "$3" "$STUB_DIR/$(name "$4")"; echo "$*" >> "$STUB_DIR/log"; fi ;;
  "s3api head-object") echo "${STUB_SIZE:-$(wc -c < "$STUB_DIR/$(name "$6")")}" ;;
  "s3api list-objects-v2") echo "${STUB_LIST:-null}" ;;
esac
""")
        os.chmod(stub, 0o755)
        self.env(PATH=self.dir + os.pathsep + os.environ['PATH'], STUB_DIR=self.dir)
        self.file = os.path.join(self.dir, 'in')
        with open(self.file, 'w') as f:
            f.write('hello')

    def env(self, **kw):
        p = mock.patch.dict(os.environ, kw)
        p.start()
        self.addCleanup(p.stop)

    def test_when_a_file_is_uploaded_then_it_can_be_read_back_and_carries_the_object_lock_checksum(self):
        s3 = ex.S3('b')
        s3.put(self.file, 'x/y.gz')
        self.assertEqual(s3.read('x/y.gz'), b'hello')
        with open(os.path.join(self.dir, 'log')) as f:
            self.assertIn('--sse AES256 --checksum-algorithm SHA256', f.read())

    def test_when_s3_holds_another_size_then_it_fails(self):
        self.env(STUB_SIZE='4')
        with self.assertRaisesRegex(ex.HourError, '4 bytes in S3, expected 5'):
            ex.S3('b').put(self.file, 'k')

    def test_when_access_is_denied_then_it_fails_with_the_reason(self):
        self.env(STUB_DENY='1')
        with self.assertRaisesRegex(ex.HourError, 'AccessDenied'):
            ex.S3('b').put(self.file, 'k')

    def test_when_the_prefix_is_empty_then_the_list_is_empty(self):
        self.assertEqual(ex.S3('b').keys('p/'), [])
        self.env(STUB_LIST='["p/a"]')
        self.assertEqual(ex.S3('b').keys('p/'), ['p/a'])


class GivenSecretsInUrls(ExportCase):
    def test_when_a_line_carries_tokens_then_they_never_reach_the_file(self):
        self.sb.add('edge_logs', at('2027-01-10 09:00:00'), msg='GET | 200 | https://x/auth/v1/verify?token=S3CRET&type=signup',
                    attrs={'request.search': '?apikey=S3CRET&select=id', 'request.url': 'https://x/cb?code=S3CRET#access_token=S3CRET&x=1'})
        self.export()
        text = gzip.decompress(self.s3.objects['observe/logs/prod/edge_logs/2027/01/10/09.ndjson.gz']).decode()
        self.assertNotIn('S3CRET', text)
        for kept in ('type=signup', 'select=id', 'x=1'):
            self.assertIn(kept, text)

    def test_given_a_postgrest_filter_on_a_code_column_then_it_is_kept(self):
        for s in ('?code=eq.AB12&select=id', '?code=not.in.(1,2)', '?status_code=eq.5', 'no parameters here'):
            self.assertEqual(ex.redact(s), s)


class GivenTheManagementApi(unittest.TestCase):
    """Real HTTP against a local server."""

    def setUp(self):
        case = self
        case.answers, case.seen = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                case.seen.append((self.path, self.headers['Authorization'], self.headers['User-Agent']))
                code, body = case.answers.pop(0)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.client = api.Client('tok-value', 60000, 3, 'http://127.0.0.1:%d' % srv.server_port, sleep=lambda s: None)

    def test_given_401_then_it_stops_at_once_and_names_the_secret_but_not_the_token(self):
        self.answers = [(401, '{"message":"Unauthorized"}')]
        with self.assertRaises(api.AuthError) as e:
            self.client.security_lints('r')
        self.assertIn('SUPABASE_BACKUP_ACCESS_TOKEN', str(e.exception))
        self.assertNotIn('tok-value', str(e.exception))
        self.assertEqual(len(self.seen), 1)

    def test_given_402_or_403_then_it_stops_at_once(self):
        for code in (402, 403):
            self.answers = [(code, 'no')]
            with self.assertRaises(api.AuthError):
                self.client.logs('r', 'select 1', 'a', 'b')

    def test_given_429_and_a_server_error_then_it_retries_and_succeeds(self):
        self.answers = [(429, ''), (502, ''), (200, '{"result":[{"a":1}]}')]
        self.assertEqual(self.client.logs('r', 'select 1', 'a', 'b'), [{'a': 1}])
        self.assertEqual(self.seen[0][1:], ('Bearer tok-value', 'db-health/1'))

    def test_given_it_keeps_failing_then_it_raises(self):
        self.answers = [(500, 'x')] * 3
        with self.assertRaisesRegex(api.ApiError, 'failed 3 times'):
            self.client.security_lints('r')

    def test_given_a_200_with_an_error_or_a_new_shape_then_it_raises(self):
        for body in ('{"error":"bad sql","result":[]}', '{"rows":[]}'):
            self.answers = [(200, body)]
            with self.assertRaises(api.ApiError):
                self.client.logs('r', 'x', 'a', 'b')
        self.answers = [(200, '{"issues":[]}')]
        with self.assertRaisesRegex(api.ApiError, 'unknown shape'):
            self.client.security_lints('r')


def lint(level, name, n=1):
    return [{'level': level, 'name': name}] * n


class GivenTheSecurityAdvisor(unittest.TestCase):
    BASE = {'warn_total': 3, 'warn_by_name': {'a': 2, 'b': 1}}

    def test_when_findings_equal_the_baseline_then_it_passes(self):
        problems, _ = adv.judge('prod', lint('WARN', 'a', 2) + lint('WARN', 'b') + lint('INFO', 'c', 600), self.BASE)
        self.assertEqual(problems, [])

    def test_when_there_is_one_error_then_it_fails(self):
        problems, _ = adv.judge('prod', lint('WARN', 'a') + lint('ERROR', 'rls_disabled'), self.BASE)
        self.assertEqual(problems, ['prod: 1 ERROR finding(s): rls_disabled x1'])

    def test_when_warn_goes_up_then_it_fails_and_says_what_is_new(self):
        problems, _ = adv.judge('prod', lint('WARN', 'a', 2) + lint('WARN', 'b', 3), self.BASE)
        self.assertEqual(problems, ['prod: WARN went up from 3 to 5. New: b x2'])

    def test_when_warn_is_one_above_the_baseline_then_it_fails(self):
        problems, _ = adv.judge('prod', lint('WARN', 'a', 2) + lint('WARN', 'b', 2), self.BASE)
        self.assertEqual(problems, ['prod: WARN went up from 3 to 4. New: b x1'])

    def test_when_entries_are_grouped_with_a_count_then_the_count_is_used(self):
        problems, _ = adv.judge('prod', [{'level': 'WARN', 'name': 'a', 'count': 9}], self.BASE)
        self.assertIn('from 3 to 9', problems[0])

    def test_when_the_answer_is_empty_then_it_is_not_a_pass(self):
        self.assertIn('no findings at all', adv.judge('prod', [], self.BASE)[0][0])

    def test_when_one_project_cannot_be_read_then_the_other_is_still_checked_and_the_run_fails(self):
        client = mock.Mock()
        client.security_lints.side_effect = [api.AuthError('no access'), lint('WARN', 'a')]
        problems, notes = adv.run(client, {'dev': {'ref': '1'}, 'prod': {'ref': '2'}}, {'dev': self.BASE, 'prod': self.BASE})
        self.assertEqual(problems, ['dev: not checked. no access'])
        self.assertTrue(notes)

    def test_given_the_committed_files_then_every_project_has_a_consistent_baseline(self):
        base, gaps = api.load('advisor-baseline.json'), api.load('known-gaps.json')
        for name in api.load('config.json')['projects']:
            self.assertEqual(base[name]['warn_total'], sum(base[name]['warn_by_name'].values()))
            for h in gaps[name]:
                ex.parse_hour(h)


class GivenNoToken(unittest.TestCase):
    def test_when_either_script_starts_then_it_exits_1_and_reports_the_secret_name(self):
        for main, args in ((adv.main, []), (ex.main, ['--bucket', 'b'])):
            for value in ('', '  '):
                with self.subTest(main=main.__module__), tempfile.TemporaryDirectory() as d, mock.patch('builtins.print'), \
                        mock.patch.dict(os.environ, {api.TOKEN_ENV: value}):
                    rep = os.path.join(d, 'r.txt')
                    self.assertEqual(main(args + ['--report', rep]), 1)
                    with open(rep) as f:
                        self.assertIn('SUPABASE_BACKUP_ACCESS_TOKEN', f.read())


class GivenTheWorkflow(unittest.TestCase):
    def test_then_each_cron_starts_exactly_one_job(self):
        for cron in re.findall(r"- cron: '([^']+)'", WF):
            self.assertEqual(WF.count("github.event.schedule == '%s'" % cron), 1, cron)

    def test_then_no_step_hides_a_failure(self):
        self.assertNotIn('continue-on-error', WF)
        self.assertNotIn('|| true', WF)

    def test_then_both_jobs_use_the_secret_the_error_text_names(self):
        self.assertEqual(WF.count('SUPABASE_ACCESS_TOKEN: ${{ secrets.%s }}' % api.SECRET), 2)

    def test_then_notify_waits_for_both_jobs_and_covers_cancelled_ones(self):
        self.assertIn('needs: [advisor, log-export]', WF)
        self.assertIn("contains(needs.*.result, 'cancelled')", WF)

    def test_when_the_export_failed_then_the_teams_card_shows_its_text_and_not_the_other_job(self):
        code = textwrap.dedent(re.search(r"<<'PY'\n(.*?)\n +PY\n", WF, re.S).group(1))
        env = dict(os.environ, ADVISOR='skipped', EXPORT='failure', ADVISOR_TEXT='', EXPORT_TEXT='prod: "GAP"\n\nx', RUN_URL='https://run')
        card = json.loads(subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, check=True).stdout)
        c = card['attachments'][0]['content']
        self.assertEqual([b['text'] for b in c['body']], ['Supabase log export: FAILED', 'prod: "GAP"\n\nx'])
        self.assertEqual(c['actions'][0]['url'], 'https://run')

    def test_then_the_script_stops_before_the_step_limit_and_the_buckets_fit_one_answer(self):
        c = api.load('config.json')['export']
        self.assertLess(c['run_min'], int(re.search(r'\n        timeout-minutes: (\d+)', WF).group(1)))
        self.assertLessEqual(3600 / c['bucket_s'], 1000)


if __name__ == '__main__':
    unittest.main()

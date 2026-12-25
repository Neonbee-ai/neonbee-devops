#!/usr/bin/env python3
"""Export Supabase edge, postgres and auth logs to S3, one file per source and UTC clock hour.

  <prefix>/<project>/<source>/YYYY/MM/DD/HH.ndjson.gz     {"id","ts","msg","attrs"} per line, ordered, unique by id
  <prefix>/<project>/_done/YYYY/MM/DD/HH.json             written last: this hour is complete (rows, sha256 per source)

Safe to run again: an hour with a _done marker is skipped, an hour without one is written again to the same keys. Recent
hours are counted again and rewritten only when late log lines made them bigger.

Never silent about loss: an hour is marked done only when the file holds at least as many unique ids as Supabase counted.
The run fails when an hour could not be exported, when one is still missing after max_lag_h, and when one is missing that
Supabase can no longer serve (accept such an hour in known-gaps.json). GitHub may start a schedule hours late or skip it;
the next run picks up every missing hour inside lookback_h.

Values of token-like query parameters are replaced before anything is written (the bucket has a 90-day object lock).
Usage: export_logs.py --bucket NAME [--report FILE] [--project NAME]"""
import argparse, collections, concurrent.futures as cf, datetime as dt, gzip, hashlib, json, os, re, subprocess, sys, tempfile, time

import supabase_api as api

H = dt.timedelta(hours=1)
UTC = dt.timezone.utc
# ?token=... in URLs (auth links, signed storage URLs, realtime apikey). `code` is also a normal column name, so a
# PostgREST filter (code=eq.X) is kept.
SECRET_PARAM = re.compile(r'(?i)((?:^|[?&#])(?:(?:access_|refresh_|provider_|id_)?token|token_hash|apikey|api_key|password|secret|client_secret|'
                          r'code_verifier|signature|x-amz-signature|x-amz-security-token|otp|code(?!=(?:not\.)?(?:eq|neq|in|like|ilike|is)\.))=)[^&\s"\'#]+')


def redact(s):
    return SECRET_PARAM.sub(r'\1[redacted]', s) if '=' in s else s


def hour_id(h):
    return h.strftime('%Y-%m-%dT%H')


def parse_hour(s):
    return dt.datetime.strptime(s, '%Y-%m-%dT%H').replace(tzinfo=UTC)


def lit(t):
    return "toDateTime64('%s', 9, 'UTC')" % t.strftime('%Y-%m-%d %H:%M:%S.%f')


def iso_bounds(a, b):
    """Whole minutes around [a, b): the endpoint rounds its range to the minute, the SQL filter is the exact one."""
    lo = a.replace(second=0, microsecond=0)
    hi = b.replace(second=0, microsecond=0)
    if hi < b:
        hi += dt.timedelta(minutes=1)
    return lo.strftime('%Y-%m-%dT%H:%M:%SZ'), hi.strftime('%Y-%m-%dT%H:%M:%SZ')


class HourError(Exception):
    pass


class S3:
    """aws CLI wrapper; credentials come from the environment (OIDC role)."""

    def __init__(self, bucket):
        self.bucket = bucket

    def _aws(self, *args, **kw):
        p = subprocess.run(['aws', *args], capture_output=True, **kw)
        if p.returncode:
            raise HourError('aws %s failed: %s' % (' '.join(args[:2]), p.stderr.decode('utf-8', 'replace').strip()[-300:]))
        return p.stdout

    def keys(self, prefix):
        out = self._aws('s3api', 'list-objects-v2', '--bucket', self.bucket, '--prefix', prefix, '--output', 'json',
                        '--query', 'Contents[].Key')
        return json.loads(out or b'null') or []

    def read(self, key):
        return self._aws('s3', 'cp', 's3://%s/%s' % (self.bucket, key), '-', '--only-show-errors')

    def put(self, path, key):
        self._aws('s3', 'cp', path, 's3://%s/%s' % (self.bucket, key), '--only-show-errors', '--sse', 'AES256',
                  '--checksum-algorithm', 'SHA256')
        size = int(self._aws('s3api', 'head-object', '--bucket', self.bucket, '--key', key, '--query', 'ContentLength',
                             '--output', 'text'))
        if size != os.path.getsize(path):
            raise HourError('%s has %d bytes in S3, expected %d' % (key, size, os.path.getsize(path)))


class Exporter:
    def __init__(self, client, s3, project, ref, never_empty, cfg, threads, now, work, run_id='', known_gaps=(), clock=time.monotonic):
        self.api, self.s3, self.project, self.ref, self.never_empty, self.c = client, s3, project, ref, never_empty, cfg
        self.threads, self.now, self.work, self.run_id, self.known_gaps, self.clock = threads, now, work, run_id, set(known_gaps), clock
        self.root = '%s/%s' % (cfg['bucket_prefix'], project)

    # -- what is there, what is missing ---------------------------------------------------------------------------
    def done_key(self, h):
        return '%s/_done/%s.json' % (self.root, h.strftime('%Y/%m/%d/%H'))

    def done_hours(self):
        out = set()
        for k in self.s3.keys(self.root + '/_done/'):
            m = re.search(r'/_done/(\d{4})/(\d\d)/(\d\d)/(\d\d)\.json$', k)
            if m:
                out.add(dt.datetime(*map(int, m.groups()), tzinfo=UTC))
        return out

    def last_closed(self):
        """Newest exportable hour (its start)."""
        return (self.now - H * self.c['settle_h']).replace(minute=0, second=0, microsecond=0) - H

    def expected(self, done):
        last = self.last_closed()
        first = min(done) if done else last - H * (self.c['first_run_h'] - 1)
        return [first + H * i for i in range(int((last - first) / H) + 1)]

    def count_hours(self, hours):
        """{(hour, source): unique ids} as Supabase counts them now; at most 24 h per call."""
        out, days = collections.Counter(), collections.defaultdict(list)
        for h in hours:
            days[h.date()].append(h)
        for hs in days.values():
            a, b = min(hs), max(hs) + H
            sql = ('select source, toString(toStartOfHour(timestamp)) h, uniqExact(id) n from logs where source in (%s) and timestamp >= %s '
                   'and timestamp < %s group by source, h order by h, source limit 1000'
                   % (', '.join("'%s'" % s for s in self.c['sources']), lit(a), lit(b)))
            for r in self.api.logs(self.ref, sql, *iso_bounds(a, b)):
                h = dt.datetime.strptime(r['h'][:13], '%Y-%m-%d %H').replace(tzinfo=UTC)
                out[h, r['source']] = int(r['n'])
        return out

    # -- one hour ---------------------------------------------------------------------------------------------------
    def windows(self, source, h, n):
        """[a, b) slices of the hour holding up to page_rows - 1 rows each (a full page may be a cut-off page)."""
        room = self.c['page_rows'] - 1
        if n <= room * 0.9:
            return [(h, h + H)]
        sec = self.c['bucket_s']
        sql = ("select toString(toStartOfInterval(timestamp, toIntervalSecond(%d))) b, count() n from logs where source = '%s' and timestamp >= %s "
               'and timestamp < %s group by b order by b limit 1000' % (sec, source, lit(h), lit(h + H)))
        out, a, size = [], h, 0
        for r in self.api.logs(self.ref, sql, *iso_bounds(h, h + H)):
            b = dt.datetime.strptime(r['b'][:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=UTC)
            if size and size + int(r['n']) > room:
                out.append((a, b))
                a, size = b, 0
            size += int(r['n'])
        return out + [(a, h + H)]           # slices touch each other, so no moment of the hour is left out

    def fetch(self, source, a, b):
        limit = self.c['page_rows']
        sql = ("select toString(id) id, toString(timestamp) ts, event_message msg, log_attributes attrs from logs where source = '%s' and "
               'timestamp >= %s and timestamp < %s order by timestamp, id limit %d' % (source, lit(a), lit(b), limit))
        rows = self.api.logs(self.ref, sql, *iso_bounds(a, b))
        if len(rows) < limit:
            return rows
        mid = a + (b - a) / 2
        if (b - a) < dt.timedelta(milliseconds=2):
            raise HourError('%s: more than %d rows within 2 ms at %s' % (source, limit, a.isoformat()))
        return self.fetch(source, a, mid) + self.fetch(source, mid, b)

    @staticmethod
    def line(r):
        attrs = r['attrs'] if isinstance(r['attrs'], dict) else json.loads(r['attrs'] or '{}')
        return json.dumps({'id': r['id'], 'ts': r['ts'], 'msg': redact(r['msg'] or ''),
                           'attrs': {k: redact(v) if isinstance(v, str) else v for k, v in attrs.items()}},
                          ensure_ascii=False, separators=(',', ':')) + '\n'

    def write_source(self, pool, source, h, n):
        """Download one source-hour to a file: (path, unique rows)."""
        path, seen = os.path.join(self.work, '%s-%s-%s.ndjson.gz' % (self.project, source, hour_id(h))), set()
        todo = self.windows(source, h, n)
        with open(path, 'wb') as raw, gzip.GzipFile(filename='', fileobj=raw, mode='wb', mtime=0) as f:
            for i in range(0, len(todo), self.threads * 2):         # small batches keep memory flat
                for rows in pool.map(lambda w: self.fetch(source, *w), todo[i:i + self.threads * 2]):
                    for r in rows:
                        if r['id'] not in seen:                     # Supabase itself stores a few lines twice
                            seen.add(r['id'])
                            f.write(self.line(r).encode('utf-8'))
        return path, len(seen)

    def export_hour(self, pool, h, counts):
        for s in self.never_empty:
            if not counts[h, s]:
                raise HourError('Supabase has no %s for this hour (retention shortened, or logging was down)' % s)
        sources = {}
        for s in self.c['sources']:
            n = counts[h, s]
            if not n:
                sources[s] = {'rows': 0}
                continue
            path, got = self.write_source(pool, s, h, n)
            try:
                if got < n:
                    raise HourError('%s: got %d of %d rows' % (s, got, n))
                key = '%s/%s/%s.ndjson.gz' % (self.root, s, h.strftime('%Y/%m/%d/%H'))
                with open(path, 'rb') as f:
                    sha = hashlib.sha256(f.read()).hexdigest()
                self.s3.put(path, key)
                sources[s] = {'rows': got, 'key': key, 'bytes': os.path.getsize(path), 'sha256': sha}
            finally:
                os.remove(path)
        mark = os.path.join(self.work, 'done.json')
        with open(mark, 'w', encoding='utf-8') as f:
            json.dump({'project': self.project, 'hour': hour_id(h), 'sources': sources, 'run': self.run_id}, f)
        self.s3.put(mark, self.done_key(h))
        return sum(x['rows'] for x in sources.values())

    # -- the run ----------------------------------------------------------------------------------------------------
    def grown(self, pool, hours, counts):
        """Exported hours that Supabase now counts more rows for."""
        def old(h):
            return json.loads(self.s3.read(self.done_key(h)))['sources']
        return [h for h, src in zip(hours, pool.map(old, hours))
                if any(counts[h, s] > src.get(s, {}).get('rows', 0) for s in self.c['sources'])]

    def run(self, stop_at):
        """(problems, notes). AuthError passes through: it stops the whole job."""
        problems, notes = [], []
        done = self.done_hours()
        if not done:
            notes.append('%s: nothing exported yet, starting %d h back' % (self.project, self.c['first_run_h']))
        want, last = self.expected(done), self.last_closed()
        oldest = self.now - H * self.c['lookback_h']
        missing = [h for h in want if h not in done and hour_id(h) not in self.known_gaps]
        lost = [h for h in missing if h < oldest]
        recheck = [h for h in done if last - H * self.c['recheck_h'] < h <= last]
        todo = [h for h in missing if h >= oldest]
        counts = self.count_hours(todo + recheck)
        failed, rows, wrote = {}, 0, 0
        with cf.ThreadPoolExecutor(self.threads) as pool:
            todo += self.grown(pool, recheck, counts)
            left = sorted(todo)
            while left and self.clock() < stop_at:
                h = left.pop(0)
                try:
                    rows += self.export_hour(pool, h, counts)
                    wrote += 1
                    print('%s %s done' % (self.project, hour_id(h)), flush=True)
                except api.AuthError:       # every further hour would fail the same way
                    raise
                except (HourError, api.ApiError) as e:
                    failed[h] = str(e)
                    print('::warning::%s %s: %s' % (self.project, hour_id(h), e), flush=True)
        if lost:
            problems.append('%s: GAP, %d hour(s) are lost, Supabase no longer has them: %s' % (self.project, len(lost), spans(lost)))
        if failed:
            h = min(failed)
            problems.append('%s: %d hour(s) could not be exported: %s. First: %s' % (self.project, len(failed), spans(failed), failed[h]))
        behind = [h for h in left if h not in done]
        late = [h for h in behind if h <= last - H * self.c['max_lag_h']]
        if late:
            problems.append('%s: export is behind, %d hour(s) older than %d h still missing: %s'
                            % (self.project, len(late), self.c['max_lag_h'], spans(late)))
        notes.append('%s: %d hour(s) written, %d rows, %d left for the next run' % (self.project, wrote, rows, len(left)))
        return problems, notes


def spans(hours):
    """'2026-12-25T01..2026-12-25T04, 2026-12-26T00' (first 5 ranges)."""
    out = []
    for h in sorted(hours):
        if out and h - out[-1][1] == H:
            out[-1][1] = h
        else:
            out.append([h, h])
    txt = [hour_id(a) if a == b else '%s..%s' % (hour_id(a), hour_id(b)) for a, b in out]
    return ', '.join(txt[:5]) + (' and %d more ranges' % (len(txt) - 5) if len(txt) > 5 else '')


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--bucket', required=True)
    ap.add_argument('--report')
    ap.add_argument('--project')
    a = ap.parse_args(argv)
    cfg, gaps, problems = api.load('config.json'), api.load('known-gaps.json'), []
    names = [a.project] if a.project else list(cfg['projects'])
    stop_at = time.monotonic() + cfg['export']['run_min'] * 60
    try:
        if not a.bucket.strip():
            raise api.ApiError('bucket name is empty: set the GitHub variable NB_DB_BACKUP_BUCKET')
        client = api.Client(api.token_from_env(), cfg['api']['max_rpm'], cfg['api']['tries'])
        for name in names:
            p = cfg['projects'][name]
            with tempfile.TemporaryDirectory(dir=os.environ.get('RUNNER_TEMP')) as work:
                x = Exporter(client, S3(a.bucket), name, p['ref'], p['never_empty'], cfg['export'], cfg['api']['threads'],
                             dt.datetime.now(UTC), work, os.environ.get('GITHUB_RUN_ID', ''), gaps[name])
                try:
                    bad, notes = x.run(stop_at)
                except (HourError, api.ApiError) as e:      # one project down must not stop the other
                    bad, notes = ['%s: export stopped. %s' % (name, e)], []
            problems += bad
            for n in notes:
                print(n)
    except api.ApiError as e:
        problems.append(str(e))
    for p in problems:
        print('::error::' + p)
    if a.report and problems:
        with open(a.report, 'w', encoding='utf-8') as f:
            f.write('\n\n'.join(problems))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())

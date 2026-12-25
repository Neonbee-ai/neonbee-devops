"""Small Supabase Management API client for the db-health job. Stdlib only.

Every failure raises ApiError with a message safe to print (never the token). A missing token, 401, 402 and 403 are
not retried: they need a person."""
import json, os, threading, time, urllib.error, urllib.parse, urllib.request

BASE = 'https://api.supabase.com'
TOKEN_ENV = 'SUPABASE_ACCESS_TOKEN'
SECRET = 'SUPABASE_BACKUP_ACCESS_TOKEN'      # the GitHub secret the workflow maps to TOKEN_ENV
HERE = os.path.dirname(os.path.abspath(__file__))


class ApiError(Exception):
    pass


class AuthError(ApiError):
    """Token problem: every other call would fail the same way, so callers stop."""


def load(name):
    with open(os.path.join(HERE, name), encoding='utf-8') as f:
        return json.load(f)


def token_from_env(env=os.environ):
    tok = (env.get(TOKEN_ENV) or '').strip()
    if not tok:
        raise AuthError('Supabase token is missing: set the GitHub secret %s on neonbee-devops' % SECRET)
    return tok


class Client:
    def __init__(self, token, max_rpm, tries, base=BASE, sleep=time.sleep):
        self.token, self.gap, self.tries, self.base, self.sleep = token, 60.0 / max_rpm, tries, base, sleep
        self.lock, self.next_at, self.calls = threading.Lock(), 0.0, 0

    def _pace(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.gap
            self.calls += 1
        if at > now:
            self.sleep(at - now)

    def get(self, path, params=None):
        url = self.base + path + ('?' + urllib.parse.urlencode(params) if params else '')
        # Cloudflare in front of api.supabase.com can refuse the default Python-urllib agent
        req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + self.token,
                                                   'Accept': 'application/json', 'User-Agent': 'db-health/1'})
        why = ''
        for n in range(1, self.tries + 1):
            self._pace()
            wait = 5 * n
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                with e:
                    body = e.read(300).decode('utf-8', 'replace').replace('\n', ' ')
                why = 'HTTP %d %s' % (e.code, body)
                if e.code == 401:
                    raise AuthError('Supabase rejected the token (HTTP 401) on %s: replace the GitHub secret %s' % (path, SECRET))
                if e.code == 403:
                    raise AuthError('Supabase token has no access (HTTP 403) to %s: %s. Check secret %s' % (path, body, SECRET))
                if e.code == 402:
                    raise AuthError('Supabase log query allowance is used up (HTTP 402) on %s: %s' % (path, body))
                if e.code != 429 and e.code < 500:
                    raise ApiError('%s: %s' % (path, why))
                try:
                    wait = max(wait, min(120, int(e.headers.get('Retry-After') or 0)))
                except ValueError:
                    pass
            except (OSError, ValueError) as e:       # network, read deadline, cut-off or non-JSON body
                why = '%s: %s' % (type(e).__name__, e)
            if n < self.tries:
                self.sleep(wait)
        raise ApiError('%s failed %d times, last: %s' % (path, self.tries, why))

    def security_lints(self, ref):
        d = self.get('/v1/projects/%s/advisors/security' % ref)
        lints = d.get('lints') if isinstance(d, dict) else None
        if not isinstance(lints, list) or any(not isinstance(x, dict) or 'level' not in x or 'name' not in x for x in lints):
            raise ApiError('security advisor answer has an unknown shape (the endpoint is experimental)')
        return lints

    def logs(self, ref, sql, start, end):
        """Rows of one logs query. start/end: whole-minute 'YYYY-MM-DDTHH:MM:SSZ', at most 24 h apart."""
        d = self.get('/v1/projects/%s/analytics/endpoints/logs' % ref,
                     {'sql': sql, 'iso_timestamp_start': start, 'iso_timestamp_end': end})
        if not isinstance(d, dict) or d.get('error') or not isinstance(d.get('result'), list):
            raise ApiError('logs query failed: %s' % json.dumps(d)[:300])
        return d['result']

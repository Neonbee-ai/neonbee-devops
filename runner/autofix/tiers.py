"""AQA auto-fix tiers (Pulse c37bea05). Pure: one failed AQA case (summary.json `cases[]` row of neonbee-qa
aqa/replay.mjs) + the source task's tags -> the tier that may act on it. No network, no LLM.

  human   P0 / security / tenant isolation / migration / RBAC: no agent, Teams + Pulse comment only
  infra   creds / login / seed data / persona permissions / CF / 5xx of the AQA infra: test data and kit
          config only (Dev/AQA tenants), never product code
  spec    the test kit is wrong (selector drift, locator timeout on a page that loaded): kit-only test agent
  product an assertion failed on a loaded page: a draft fix PR to develop, a human merges
  skip    passed / flaky / quarantined for a known reason the kit records itself
  unknown no rule matched: Haiku may suggest one of the above (never `product` without an AqaAssertion)

Order matters: human first (it must win over every other rule), then infra, spec, product."""
import re

TIERS = ('human', 'infra', 'spec', 'product', 'skip', 'unknown')

HUMAN_TAGS = {'p0', 'security', 'tenant', 'tenancy', 'migration', 'rls', 'critical'}
HUMAN_TEXT = re.compile(
    r'\b(cross[- ]?tenant|tenant (?:isolation|leak)|other tenant|another tenant|starter tenant .* growth|'
    r'rls|row[- ]level|migration|sql injection|xss|csrf|ssrf|secret|token leak|privilege|escalat\w*|'
    r'rejected with 40[13]|returns? 40[13]|bypass|permission toggle|separate .*permission|'
    r'grant\w* .* (?:delete|edit|void)|revok\w*|rbac)\b', re.I)
HUMAN_PATHS = re.compile(r'(^|/)(database/)?migrations?/|\.sql$', re.I)

INFRA_TEXT = re.compile(
    r'no credentials configured|login \S+ failed|sign-?in failed|no creds |needs seed|EnvBroken|'
    r'net::ERR_|ECONNRE(?:SET|FUSED)|ENOTFOUND|ETIMEDOUT|socket hang up|blocked by Cloudflare|'
    r'Access Denied|required permissions to access this page|preview .*(?:asleep|503)|'
    r'needs a .*(?:persona|QA user|custom role|seed)|runner has fixed roles', re.I)
LOCATOR_TIMEOUT = re.compile(r'TimeoutError: locator\.\w+: Timeout \d+ms exceeded|waiting for (?:getBy|locator)', re.I)
AQA_HOSTS = re.compile(r'^https://(dev-dashboard|dev-api|pr-[\w-]+|dashboard|api)\.(skyoffice360\.com|neonbee\.app)/', re.I)
SPEC_TEXT = re.compile(r'strict mode violation|is not a function|Cannot read propert|SyntaxError|ReferenceError|'
                       r'Unknown (?:persona|tenant)|selector .*resolved to 0', re.I)


def _tags(task):
    return {str(t).strip().lower() for t in (task or {}).get('tags') or []}


def tier(case, task=None, paths=()):
    """-> (tier, reason). case = {title, verdict, reason?, error?, url?, pageText?}; task = {tags, priority};
    paths = files a candidate fix would touch (used to send migrations to a human)."""
    v = str(case.get('verdict') or '').lower()
    title, err = str(case.get('title') or ''), str(case.get('error') or '')
    text = ' '.join((title, err, str(case.get('reason') or ''), str(case.get('pageText') or '')))
    if v in ('pass', 'flaky'):
        return 'skip', v
    tags = _tags(task)
    if tags & HUMAN_TAGS or str((task or {}).get('priority') or '').lower() == 'critical':
        return 'human', 'source task tagged ' + ','.join(sorted(tags & HUMAN_TAGS) or ['critical'])
    if any(HUMAN_PATHS.search(p or '') for p in paths):
        return 'human', 'fix would touch a migration/SQL file'
    if v in ('bug', 'fail') and HUMAN_TEXT.search(title + ' ' + err):
        return 'human', 'security / tenant / RBAC case: ' + HUMAN_TEXT.search(title + ' ' + err).group(0)[:60]
    if v == 'quarantined':
        return ('infra', 'persona/seed the runner lacks') if INFRA_TEXT.search(text) else ('skip', 'quarantined')
    if case.get('blockedByCf') or INFRA_TEXT.search(text):
        m = INFRA_TEXT.search(text)
        return 'infra', 'infra: ' + (m.group(0) if m else 'cloudflare')
    if v == 'spec-error' or SPEC_TEXT.search(err):
        return 'spec', 'spec-error: ' + (err.splitlines()[0][:120] if err else 'kit')
    if LOCATOR_TIMEOUT.search(err):
        if AQA_HOSTS.search(str(case.get('url') or '')) and '/login' not in str(case.get('url')):
            return 'spec', 'locator timeout on a loaded app page (selector drift)'
        return 'infra', 'locator timeout before the app loaded'
    if v in ('bug', 'fail') and 'AqaAssertion' in err:
        return 'product', 'assertion failed on a loaded page'
    if v == 'bug' and re.search(r'\b5\d\d\b', err):
        return 'product', 'app 5xx'
    return 'unknown', 'no rule matched'


def plan(cases, task=None):
    """Group failed cases by tier. -> {tier: [case + {'tier','why'}]} (skip dropped)."""
    out = {}
    for c in cases:
        t, why = tier(c, task)
        if t != 'skip':
            out.setdefault(t, []).append(dict(c, tier=t, why=why))
    return out

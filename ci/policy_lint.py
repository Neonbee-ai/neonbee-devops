#!/usr/bin/env python3
"""policy-lint: ci/policy.json is the only place a CI/CD lifecycle, time or cost knob may be written.

Scans runner/, scripts/ and .github/ and reports (file:line: rule: text):
  knob-literal   a number assigned to an idle/lifetime/timeout/cap/retry/backoff/grace/budget style name, or used as an
                 env/`${VAR:-N}` default for one. The ONLY allowed literal is `timeout-minutes: N` in a workflow
                 (GitHub needs the number in the YAML; tests/test_policy_invariants.py pins each one to the policy).
  runner-label   runs-on ubuntu-latest / macmini / mini / contabo / bare self-hosted without an nbci label.
  gate-host      a GATE_HOSTS default that names a Mac Mini.
I/O call deadlines (`urlopen(..., timeout=20)`, `notify(..., window_s=3600)`) are not lifecycle knobs and are skipped; a
`def f(x, timeout=30)` default is. Violations that predate this lint are a RATCHET in ci/policy-lint-baseline.txt: a new
one fails, and a baseline entry that no longer matches fails too (delete it), so the list only shrinks. The baseline
is CODEOWNERS-protected. Exit 0 = clean, 1 = violations. Usage: policy_lint.py [repo_root]"""
import os, re, sys

ROOTS = ('runner', 'scripts', '.github')
EXTS = ('.py', '.sh', '.yml', '.yaml', '.mjs', '.js', '.service')
SKIP_DIRS = {'__pycache__', 'node_modules', '.git'}
NBCI_LABEL = re.compile(r'^(runner-vm|nb-[a-z]+(?:-[a-z0-9]+)*|nbci[\w-]*)$')
BAD_LABEL = re.compile(r'ubuntu-latest|macmini|mac-mini|contabo|\bmini\b|macos', re.I)
# names of lifecycle / time / cost knobs
WORD = (r'idle|life(?:time)?|max_?run|timeout|_cap\b|\bcap_|daily_cap|per_target_daily_cap|retr(?:y|ies)|attempts?|backoff|grace|ttl|max_?age|'
        r'expir\w*|budget|max_?vms|max_?live|stale|deadline|window')
NAME = r'(?:[A-Za-z_][\w.-]*)?(?:%s)[\w.-]*' % WORD
KNOB = [
    re.compile(r'\$\{(%s):-\d+\}' % NAME, re.I),                                   # ${IDLE_S:-180}
    re.compile(r'''(?:\bE|environ\.get|getenv)\(\s*['"]%s['"]\s*,\s*['"]?\d+''' % NAME, re.I),   # E('IDLE_S', '180')
    re.compile(r'''(?<![\w-])(%s)\s*(?:=|:)\s*['"]?\d{2,}\b''' % NAME, re.I),  # idle_s = 180 / "ttl": 60
]
TIMEOUT_MIN = re.compile(r'^\s*(?:-\s*)?timeout-minutes:\s*(\d+|\$\{\{.*\}\})\s*$')
CALL_SITE = re.compile(r'\b(?:timeout|window_s)=\d+\s*[,)\]]')   # a call passing a deadline / dedupe window
GATE_HOST = re.compile(r'GATE_HOSTS\S*\s*[=:]\s*[^\n]*mac', re.I)
RUNS_ON = re.compile(r'^\s*runs-on:\s*(.*)$')


def _strip(line, path):
    if path.endswith(('.py', '.sh', '.yml', '.yaml', '.service')):
        line = re.sub(r'(^|\s)#.*$', '', line)
    return line


def lint_text(path, text):
    """Violations for one file: [(lineno, rule, line)]. `path` only picks the comment syntax and workflow rules."""
    out = []
    is_wf = '.github/workflows/' in path.replace('\\', '/') or '.github/actions/' in path.replace('\\', '/')
    lines = text.splitlines()
    for i, raw in enumerate(lines, 1):
        line = _strip(raw, path)
        if not line.strip():
            continue
        if is_wf and TIMEOUT_MIN.match(line):
            continue
        if GATE_HOST.search(line):
            out.append((i, 'gate-host', raw.strip()))
        m = RUNS_ON.match(line)
        if is_wf and m:
            val = m.group(1)
            if not val:                                  # block list: gather the following '- x' lines
                j = i
                while j < len(lines) and re.match(r'^\s*-\s', lines[j]):
                    val += ' ' + lines[j]; j += 1
            if BAD_LABEL.search(val):
                out.append((i, 'runner-label', raw.strip()))
            elif 'self-hosted' in val and not any(NBCI_LABEL.match(t) for t in re.findall(r'[\w-]+', val)):
                out.append((i, 'runner-label', raw.strip()))
            continue
        if CALL_SITE.search(line) and 'def ' not in line:
            continue
        if any(k.search(line) for k in KNOB):
            out.append((i, 'knob-literal', raw.strip()))
    return out


def lint_repo(root):
    out = []
    for r in ROOTS:
        for dp, dns, fns in os.walk(os.path.join(root, r)):
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                p = os.path.join(dp, fn)
                if fn.endswith(EXTS) and not fn.startswith('test-'):
                    rel = os.path.relpath(p, root)
                    for ln, rule, txt in lint_text(rel, open(p, encoding='utf-8', errors='replace').read()):
                        out.append('%s:%d: %s: %s' % (rel, ln, rule, txt[:160]))
    return out


BASELINE = os.path.join('ci', 'policy-lint-baseline.txt')


def key(v):
    """Line-number-free identity of a violation, so edits elsewhere in a file never churn the baseline."""
    path, _ln, rest = v.split(':', 2)
    return '%s:%s' % (path, ' '.join(rest.split()))


def check(root):
    """(new violations, stale baseline entries)."""
    found = [key(v) for v in lint_repo(root)]
    try:
        base = [x.rstrip('\n') for x in open(os.path.join(root, BASELINE)) if x.strip() and not x.startswith('#')]
    except OSError:
        base = []
    return sorted(set(found) - set(base)), sorted(set(base) - set(found))


if __name__ == '__main__':
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    root = args[0] if args else os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
    if '--write-baseline' in sys.argv:
        open(os.path.join(root, BASELINE), 'w').write('# policy-lint ratchet: pre-existing knob literals. Only ever delete lines.\n' +
                                                      '\n'.join(sorted(set(key(v) for v in lint_repo(root)))) + '\n')
        sys.exit(0)
    new, stale = check(root)
    for v in new:
        print('NEW   ' + v)
    for v in stale:
        print('STALE (fixed: delete it from %s) %s' % (BASELINE, v))
    print('policy-lint: %d new, %d stale baseline entries' % (len(new), len(stale)))
    sys.exit(1 if new or stale else 0)

#!/usr/bin/env python3
"""runs-on guard (plan item 2.3): a module repo's workflows may only ask for runner labels the org actually serves.

Scans <root>/.github/workflows/*.yml|*.yaml (never *.standalone-bak) and reports every job whose literal `runs-on` is
  bare-self-hosted  only self-hosted / Linux / X64: any runner of the org may take it (no lane, no nbci class)
  github-hosted     a GitHub-hosted image (ubuntu-*, macos-*, windows-*): CI runs on our runners only
  unknown-label     a label no runner carries (allow-list = every label in ci/runner-labels.json: classes[].labels,
                    ci_labels, fallback.labels), so the job would queue forever
A `runs-on` that is an expression (`${{ ... }}`, also inside a list) passes: its value is only known at run time.
A job that calls a reusable workflow (`uses:`) has no runs-on and passes; the callee is checked in its own repo.

Mode = ci/policy.json runs_on_guard.mode (the one knob; no env/input override):
  warn     ::warning annotations, exit 0 (rollout default while repos still carry bare self-hosted)
  enforce  ::error annotations, exit 1 (fails the PR gate's Security job)
  off      no scan
Flip to enforce: a PR to neonbee-devops setting runs_on_guard.mode to "enforce" in ci/policy.json. Every caller runs
the action @main, so it takes effect for all repos on merge to main.

stdlib only (the runner has no PyYAML). Usage: runs_on_guard.py [--root DIR] [--mode warn|enforce|off]"""
import argparse, glob, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
LABELS_FILE = os.path.join(HERE, 'runner-labels.json')
POLICY_FILE = os.path.join(HERE, 'policy.json')
MODES = ('off', 'warn', 'enforce')
BASE = {'self-hosted', 'linux', 'x64'}
HOSTED = re.compile(r'^(ubuntu|macos|windows)-', re.I)
COMMENT = re.compile(r'(^|\s)#.*$')
EXPR = object()   # runs-on value only known at run time


def allowed_labels(cfg):
    """Every label a runner of the org carries, lower-cased (GitHub matches labels case-insensitively)."""
    out = set(cfg.get('ci_labels') or []) | set((cfg.get('fallback') or {}).get('labels') or [])
    for c in cfg.get('classes') or []:
        out |= set(c.get('labels') or [])
    return {x.lower() for x in out}


def policy_mode(policy):
    mode = (policy.get('runs_on_guard') or {}).get('mode', 'warn')
    return mode if mode in MODES else 'warn'


def _unquote(s):
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in '"\'' else s


def _flow_items(s):
    return [_unquote(x) for x in s.strip()[1:-1].split(',') if x.strip()]


def _parse_value(v, lines, i, ind):
    """Labels of one runs-on value (v = text after the colon on line index i), EXPR, or [] when there is none."""
    v = v.strip()
    if '${{' in v:
        return EXPR
    if v.startswith('['):
        return _flow_items(v)
    if v.startswith('{'):
        m = re.search(r'labels\s*:\s*(\[[^\]]*\]|[^,}]+)', v)
        if not m:
            return []
        lab = m.group(1).strip()
        return _flow_items(lab) if lab.startswith('[') else [_unquote(lab)]
    if v:
        return [_unquote(v)]
    block = []                                    # block list or block mapping on the following deeper lines
    for raw in lines[i + 1:]:
        s = COMMENT.sub('', raw).rstrip()
        if not s.strip():
            continue
        if len(s) - len(s.lstrip(' ')) <= ind:
            break
        block.append(s)
    if any('${{' in s for s in block):
        return EXPR
    items = [_unquote(s.strip()[1:]) for s in block if s.strip().startswith('- ')]
    for s in block:                               # mapping form {group, labels}
        m = re.match(r'\s*labels\s*:\s*(.*)$', s)
        if m and m.group(1).strip():
            lab = m.group(1).strip()
            return _flow_items(lab) if lab.startswith('[') else [_unquote(lab)]
    return items                                  # '- x' lines (also under labels:); group-only mapping = []


def runs_on_entries(text):
    """[(lineno, labels | EXPR)] for every job-level `runs-on` under the top-level `jobs:` key."""
    lines = text.splitlines()
    out, in_jobs, job_ind, prop_ind = [], False, None, None
    for i, raw in enumerate(lines):
        s = COMMENT.sub('', raw).rstrip()
        if not s.strip():
            continue
        ind = len(s) - len(s.lstrip(' '))
        if ind == 0:
            in_jobs, job_ind, prop_ind = s == 'jobs:', None, None
            continue
        if not in_jobs:
            continue
        if job_ind is None:
            job_ind = ind
        if ind <= job_ind:
            prop_ind = None                       # next job id
            continue
        if prop_ind is None:
            prop_ind = ind
        if ind != prop_ind:
            continue
        m = re.match(r'\s*runs-on\s*:(.*)$', s)
        if m:
            out.append((i + 1, _parse_value(m.group(1), lines, i, ind)))
    return out


def check_labels(labels, allow):
    """[(rule, message)] for one literal runs-on label list."""
    if labels is EXPR or not labels:
        return []
    low = [x.lower() for x in labels]
    if set(low) <= BASE and 'self-hosted' in low:
        return [('bare-self-hosted', 'runs-on %s has no lane label (add e.g. nb-auto)' % labels)]
    out = [('github-hosted', 'runs-on %s is a GitHub-hosted image; use our runner labels' % x)
           for x in labels if HOSTED.match(x)]
    out += [('unknown-label', 'runs-on label "%s" is carried by no runner (ci/runner-labels.json)' % x)
            for x in labels if not HOSTED.match(x) and x.lower() not in allow]
    return out


def workflow_files(root):
    d = os.path.join(root, '.github', 'workflows')
    return sorted(glob.glob(os.path.join(d, '*.yml')) + glob.glob(os.path.join(d, '*.yaml')))


def scan(root, allow):
    """[(relpath, lineno, rule, message)] over the repo's workflows."""
    out = []
    for f in workflow_files(root):
        rel = os.path.relpath(f, root)
        with open(f, encoding='utf-8', errors='replace') as fh:
            text = fh.read()
        for line, labels in runs_on_entries(text):
            out += [(rel, line, r, m) for r, m in check_labels(labels, allow)]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--root', default=os.getcwd())
    ap.add_argument('--mode', choices=MODES)
    ap.add_argument('--labels', default=LABELS_FILE)
    ap.add_argument('--policy', default=POLICY_FILE)
    a = ap.parse_args(argv)
    mode = a.mode or policy_mode(json.load(open(a.policy)))
    if mode == 'off':
        print('runs-on guard: off (ci/policy.json runs_on_guard.mode)')
        return 0
    found = scan(a.root, allowed_labels(json.load(open(a.labels))))
    level = 'error' if mode == 'enforce' else 'warning'
    for rel, line, rule, msg in found:
        print('::%s file=%s,line=%d,title=runs-on guard (%s)::%s' % (level, rel, line, rule, msg))
    print('runs-on guard: %d violation(s), mode %s' % (len(found), mode))
    return 1 if found and mode == 'enforce' else 0


if __name__ == '__main__':
    sys.exit(main())

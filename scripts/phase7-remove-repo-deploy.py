#!/usr/bin/env python3
"""Phase 7 codemod: remove ONLY the develop (Dev) deploy path from a module repo's .github/workflows/deploy.yml.

What it changes (text edits, so comments and formatting survive):
  1. drops `develop` from `on.push.branches`;
  2. guards job `deploy` with `github.ref != 'refs/heads/develop'` so a manual workflow_dispatch on develop cannot
     reach the old deploy either.
Everything else stays: PR preview jobs (feat/**, fix/**), preview-teardown, the qa (Staging) deploy; deploy-prod.yml is
never read or written.

Usage: phase7-remove-repo-deploy.py [--dry-run] PATH_TO_deploy.yml
Exit: 0 = applied / already applied (idempotent), 2 = refused (reason on stderr, file untouched).
"""
import difflib
import re
import sys

import yaml

GUARD = "github.ref != 'refs/heads/develop'"
ALLOWED_TRIGGERS = {'push', 'workflow_dispatch', 'delete'}
ALLOWED_JOBS = {'deploy', 'preview', 'preview-teardown'}
DEPLOY_USES = re.compile(r'^Neonbee-ai/neonbee-devops/\.github/workflows/neonbee-deploy-(backend|vite-mfe|nextjs|s3-release)\.yml@')


class Refuse(Exception):
    pass


def _load(text):
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Refuse('not valid YAML: %s' % str(e).splitlines()[0])
    if not isinstance(doc, dict):
        raise Refuse('top level is not a mapping')
    # PyYAML reads the key `on` as boolean True.
    on = doc.get('on', doc.get(True))
    if isinstance(on, dict) is False:
        raise Refuse('`on:` is not a mapping of triggers')
    extra = set(on) - ALLOWED_TRIGGERS
    if extra:
        raise Refuse('unsupported trigger(s): %s' % ', '.join(sorted(map(str, extra))))
    push = on.get('push')
    if not isinstance(push, dict) or not isinstance(push.get('branches'), list):
        raise Refuse('`on.push.branches` is not a list')
    jobs = doc.get('jobs')
    if not isinstance(jobs, dict) or 'deploy' not in jobs:
        raise Refuse('no job named `deploy`')
    unknown = set(jobs) - ALLOWED_JOBS
    if unknown:
        raise Refuse('unknown job(s) besides deploy/preview/preview-teardown: %s' % ', '.join(sorted(unknown)))
    dj = jobs['deploy']
    if not isinstance(dj, dict) or not DEPLOY_USES.match(str(dj.get('uses', ''))):
        raise Refuse('job `deploy` does not call a neonbee-devops deploy reusable workflow')
    for name, j in jobs.items():
        need = j.get('needs') if isinstance(j, dict) else None
        need = [need] if isinstance(need, str) else (need or [])
        if name != 'deploy' and 'deploy' in need:
            raise Refuse('job `%s` depends on `deploy`' % name)
    return push['branches'], dj


def _edit_branches(lines):
    """Remove `develop` from the push.branches list (inline flow list or block list). Returns True if changed."""
    in_on = in_push = False
    for i, ln in enumerate(lines):
        if re.match(r'^on:\s*$', ln):
            in_on = True
            continue
        if in_on and re.match(r'^\S', ln) and not ln.startswith('#'):
            break
        if in_on and re.match(r'^  push:\s*$', ln):
            in_push = True
            continue
        if in_push and re.match(r'^  \S', ln):
            in_push = False
        if in_push:
            m = re.match(r'^(\s+branches:\s*)\[(.*)\](\s*(#.*)?)$', ln)
            if m:
                items = [x.strip() for x in m.group(2).split(',') if x.strip()]
                kept = [x for x in items if x.strip('\'"') != 'develop']
                if len(kept) == len(items):
                    return False
                if not kept:
                    raise Refuse('removing develop would leave `on.push.branches` empty')
                lines[i] = '%s[%s]%s' % (m.group(1), ', '.join(kept), m.group(3))
                return True
            if re.match(r'^\s+branches:\s*$', ln):
                j = i + 1
                block = []
                while j < len(lines) and re.match(r'^\s+-\s', lines[j]):
                    block.append(j)
                    j += 1
                hit = [k for k in block if re.sub(r'\s+#.*$', '', lines[k]).split('-', 1)[1].strip().strip('\'"') == 'develop']
                if not hit:
                    return False
                if len(hit) == len(block):
                    raise Refuse('removing develop would leave `on.push.branches` empty')
                del lines[hit[0]]
                return True
            if re.match(r'^\s+branches:', ln):
                raise Refuse('`on.push.branches` has an unsupported layout')
    raise Refuse('could not locate `on.push.branches` in the text')


def _edit_guard(lines):
    """Add the develop guard to job `deploy`'s `if`. Returns True if changed."""
    start = next((i for i, ln in enumerate(lines) if re.match(r'^  deploy:\s*(#.*)?$', ln)), None)
    if start is None:
        raise Refuse('could not locate job `deploy` in the text')
    end = start + 1
    while end < len(lines) and not re.match(r'^  \S', lines[end]) and not re.match(r'^\S', lines[end]):
        end += 1
    for i in range(start + 1, end):
        m = re.match(r'^    if:\s*(.*?)\s*$', lines[i])
        if not m:
            continue
        val = m.group(1)
        if GUARD in val:
            return False
        if not val or val[0] in '\'"|>' or val.startswith('${{') or '#' in val:
            raise Refuse('job `deploy` has an `if:` shape this codemod does not edit: %s' % (val[:40] or '(block)'))
        wrapped = '(%s)' % val if '||' in val else val
        lines[i] = '    if: %s && %s' % (wrapped, GUARD)
        return True
    lines.insert(start + 1, '    if: %s' % GUARD)
    return True


def transform(text):
    """Return the new text (equal to `text` when already applied). Raises Refuse on an unknown shape."""
    branches, _ = _load(text)
    lines = text.split('\n')
    changed = False
    if 'develop' in [str(b) for b in branches]:
        changed |= _edit_branches(lines)
    changed |= _edit_guard(lines)
    new = '\n'.join(lines)
    if changed:
        _load(new)  # the result must still be a shape we understand
        branches2, _ = _load(new)
        if 'develop' in [str(b) for b in branches2]:
            raise Refuse('develop is still in on.push.branches after the edit')
    return new


def main(argv):
    dry = '--dry-run' in argv
    paths = [a for a in argv if not a.startswith('--')]
    if len(paths) != 1:
        print('usage: phase7-remove-repo-deploy.py [--dry-run] PATH', file=sys.stderr)
        return 2
    path = paths[0]
    try:
        with open(path, encoding='utf-8') as f:
            text = f.read()
    except OSError as e:
        print('refused: cannot read %s: %s' % (path, e), file=sys.stderr)
        return 2
    try:
        new = transform(text)
    except Refuse as e:
        print('refused: %s' % e, file=sys.stderr)
        return 2
    if new == text:
        print('already applied: %s' % path)
        return 0
    if dry:
        sys.stdout.writelines(difflib.unified_diff(text.splitlines(True), new.splitlines(True), 'a/' + path, 'b/' + path))
        return 0
    with open(path, 'w', encoding='utf-8') as f:
        f.write(new)
    print('updated: %s' % path)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

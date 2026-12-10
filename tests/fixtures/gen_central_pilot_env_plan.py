"""Baseline: sha256 of every central_pilot .env plan / resolved cfg rendered by the CURRENT code with deterministic fake secrets."""
import hashlib, json, os, sys
ROOT = sys.argv[1]
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
import nbci_deploy as D
P = json.load(open(os.path.join(ROOT, 'ci', 'policy.json')))
fake = {n: 'v-' + n for n in D.needed_secrets(P, 'env')}
out = {}
for r in P['deploy']['central_pilot']:
    for b in P['deploy']['central_branches']:
        cfg = D.resolve(r, b, P)
        h = lambda x: hashlib.sha256(x.encode()).hexdigest()
        env = h(D.render_env(cfg, fake, 'a' * 40)[0]) if cfg['kind'] == 'backend' else None
        out['%s@%s' % (r, b)] = {'cfg': h(json.dumps(cfg, sort_keys=True)), 'env': env}
print(json.dumps(out, indent=1, sort_keys=True))

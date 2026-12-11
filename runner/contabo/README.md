# Contabo persistent CI runner host

`provision.sh` turns a fresh Ubuntu host into the always-on `contabo-ci-1..N` runners of the Neonbee-ai org (GCP VMs are overflow only, see `ci/policy.json` routing).
It installs git, rsync, jq, python3, build tools, Node 22 (also into the setup-node tool cache), gitleaks, semgrep and Playwright Chromium, a disk guard job hook and a ufw firewall (SSH only).
It registers `SLOTS` runners (default 6) as systemd services with the labels in `LABELS=` (keep in sync with `ci/runner-labels.json`; `tests/test_runs_on_guard.py` checks it).
Run as root on the host: `RT=<registration token> SLOTS=6 bash provision.sh` (token: org Settings > Actions > Runners > New runner; it is never stored in this repo).
It is idempotent: installed tools, the runner tarball and already-registered slots (`/opt/actions-runner-N/.runner`) are skipped, so a re-run only adds missing slots.
Changing labels on an existing slot needs the GitHub API or a re-registration (remove `.runner`, re-run); a re-run alone does not relabel.
It prints `PROVISION_DONE` at the end; `set -euxo pipefail` stops on the first error.

## Second deploy runner (`contabo-deploy-1`, label `nb-deploy-v2`)

`provision-deployer.sh` adds a deploy runner next to the CI slots: unix user `deployer` (no sudo, home 0700), `/opt/actions-runner-deployer-1` (0700), runner group `deploy`, label `nb-deploy-v2` only, systemd with MemoryMax 4G / PrivateTmp / NoNewPrivileges and its own tool cache (never the `runner`-writable `/opt/hostedtoolcache`).
The controller's `ctl-deploy-1` stays as the backup (same label and group). The name prefix `contabo-deploy-` is in `ci/policy.json` `routing.external_runner_prefixes`, so the controller never deregisters it; never name it `nbci-*`.
The script fails if `runner` (PR code) can read the deploy runner, and warns if `deployer` can read a CI runner's credentials.

```
# token: gh api -X POST orgs/Neonbee-ai/actions/runners/registration-token --jq .token
sudo -i; read -rs REG_TOKEN; export REG_TOKEN RUNNER_GROUP=deploy
bash provision-deployer.sh                  # idempotent; prints 'active' + 'ready'
# rollback (remove token: .../actions/runners/remove-token); contabo-ci-* untouched
read -rs REMOVE_TOKEN; export REMOVE_TOKEN; bash provision-deployer.sh --uninstall
```
Logs: `journalctl -u actions.runner.Neonbee-ai.contabo-deploy-1 -n 100`.

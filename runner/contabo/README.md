# Contabo persistent CI runner host

`provision.sh` turns a fresh Ubuntu host into the always-on `contabo-ci-1..N` runners of the Neonbee-ai org (GCP VMs are overflow only, see `ci/policy.json` routing).
It installs git, rsync, jq, python3, build tools, Node 22 (also into the setup-node tool cache), gitleaks, semgrep and Playwright Chromium, a disk guard job hook and a ufw firewall (SSH only).
It registers `SLOTS` runners (default 6) as systemd services with the labels in `LABELS=` (keep in sync with `ci/runner-labels.json`; `tests/test_runs_on_guard.py` checks it).
Run as root on the host: `RT=<registration token> SLOTS=6 bash provision.sh` (token: org Settings > Actions > Runners > New runner; it is never stored in this repo).
It is idempotent: installed tools, the runner tarball and already-registered slots (`/opt/actions-runner-N/.runner`) are skipped, so a re-run only adds missing slots.
Changing labels on an existing slot needs the GitHub API or a re-registration (remove `.runner`, re-run); a re-run alone does not relabel.
It prints `PROVISION_DONE` at the end; `set -euxo pipefail` stops on the first error.

# nb-ci controller (design v3)

Always-on free-tier e2-micro `nbci-controller` (us-central1-a) running systemd `nbci` + Caddy. One VM per
job from image family `nb-ci-runner`; Spot for every class (no standard class since Phase 6 step 7; deploys ship from the one `nb-deploy-v2` runner); 90-min DELETE limit; deleted
at job end / 5 min without a job; stopped VMs and orphan disks swept. route/notify run on 2 local runners.

| File | Role |
|---|---|
| `nbci.py` | controller loop, webhook receiver, VM lifecycle, spend cap, fallback, heartbeat, daily report |
| `nbci_logic.py` | pure decisions (tested in `tests/test_nbci.py`) |
| `nbci_io.py` | GitHub App / token, GCE + Secret Manager via the attached SA, Teams |
| `nbci_deploy.py` | Phase 5 central deploy: pilot push -> `repository_dispatch` `nb-deploy` to neonbee-devops, which runs `.github/workflows/deploy.yml` from main (the policy pilot list is the canary; policy `deploy`), artifact layout, dedupe |
| `nb_release.py` | merge train, manifest order, migration hold, develop promotion, Pulse `released` |
| `provision.sh` | one-time: custom role, SA (no keys), secrets, firewall, the e2-micro |
| `bootstrap.sh` | VM boot: Caddy, code checkout via the App, systemd units, 2 local runners, daily self-update |
| `watchdog.sh` | dead-man check, restarts only `nbci` |
| `nbci-set-ref.sh` | one command: move the controller to a neonbee-devops ref/sha (deploy or roll back) |
| `../image/slots.sh` | packed VM: N one-job runner slots, refilled by the controller, VM reused until 3 min idle |
| `night-train.mjs` + `night-train-run.py` | overnight release train (systemd `night-train.timer`, 15 min, API-only); metadata `nbci-night-train=off\|dry\|live`, `nbci-nt-deadline` |
| `../image/provision.sh` | runner image contents (Node 22, runner, Playwright Chromium, gitleaks, semgrep, npm cache) |

Config: `ci/runner-labels.json` (classes, prices, fallback, quota), `ci/release-manifest.json`.
Off switch: stop the controller (`nbci-stop-all.sh`); no per-repo mode. `DRY_RUN=1` (default) logs every action, changes nothing.
Ops: `nbci.py status` (read-only) · `once` · `drain` · `build-image` · `set-hook` · `redeliver`. Runbook (stop, rollback, alerts, secrets): `RUNBOOK.md`.

GitHub App permissions: org self-hosted runners (write), org variables (write); repo actions, checks,
metadata (read), contents, pull requests, issues (write). The central gate/deploy and AQA auth need only actions:read,
contents:write, pull_requests:write (see RUNBOOK "Central gate, deploy and AQA GitHub auth"); checks:write is not used. Events: workflow_job, push, pull_request,
check_suite, workflow_run. Measured: a reconcile pass costs 29 calls cold, 1 call warm (+28 free 304s).

Isolation (v3.1, Phase 6 step 8: every repo): repo-code jobs route to `nb-ci` / `nb-auto`; per-run route/notify jobs
to `nb-route` (contabo-ci-1..5 + the route-only slot contabo-ci-route-1, GCP `legacy` overflow), never to the controller;
the controller's 2 `nb-ctl` runners keep only the central gate.yml route/verdict, deploy.yml route and rare ops jobs. No fallback runner: nb-ci never hands labels to a Mac Mini. One train per repo+base:
failing PRs are ejected, the rest carry on. Flaky infra (runner lost, preemption, network) is re-run once and never
counted as a code failure. Pulse (`nb_pulse.py`): comment + `fixing` + one bug per task+check + failed test cases on
failure; bug closed + `reverify` on the fix; queued and retried, never blocking CI; AutoQA hook = JSON spool files.
Runner boot: ci/policy.json `vm.boot` = `image` (family nb-ci-runner) or `startup` (all lifecycle/time/cost values live in ci/policy.json, never env/metadata):
stock ubuntu-2404 runs `../image/provision.sh` as startup-script per job, no custom image, image build/check disabled.

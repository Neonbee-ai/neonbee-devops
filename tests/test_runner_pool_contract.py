"""Every CI job builds on the runner VM or, when routed, on GCP burst runners.

The Mac Minis are reserved for autonomous QA, and the Dev VM (dev-vm-01 also
carries the `contabo` label) only receives dist — it never builds.
A `route` job (on the dedicated nb-route runners) picks the lane for the
heavy jobs: `[self-hosted, nb-ci]` (Phase 6 step 4, was runner-vm / nb-auto) or a burst lane.

Phase 6 (documents/ci-cd/phase6-runner-labels-design-2026-12-10.md section 3.3): a job that holds deploy keys
(secrets.*SSH*, ssh-agent, PROD_SERVER_IP) runs on the one deploy runner (nb-deploy-v2) and runs no repo code; a
workflow with an nb-deploy-v2 job is never triggered by a pull request.
"""
import glob
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.yml")))
# Housekeeping that must reach every Linux runner's own workspace.
EVERY_RUNNER = {"cleanup-runner-workspace.yml"}
RUNNER_VM = "[self-hosted, runner-vm]"
ROUTER = "[self-hosted, nb-route]"
# the controller's nb-ctl runners: only central gate.yml route/verdict, deploy.yml route and rare ops jobs (route/notify of the
# reusable workflows run on ROUTER = nb-route: contabo-ci-* + contabo-ci-route-1, never the e2-micro controller)
CTL = "[self-hosted, nb-ctl]"
ROUTED = "${{ fromJSON(needs.route.outputs.runs_on) }}"
# Reusable deploy workflows: the caller's route job picks the lane and passes it in as runs_on.
FROM_CALLER = "${{ fromJSON(inputs.runs_on) }}"
# deploy jobs: non-Spot nb-deploy lane from the route job (NB_CI_MODE=auto), else the routed lane
DEPLOY = "${{ fromJSON(needs.route.outputs.deploy_runs_on) }}"
# central deploy.yml / gate.yml pin their labels: repo code on nb-ci, the ship job on nb-deploy-v2 (Phase 6 step 3)
DEPLOY_V2 = "[self-hosted, nb-deploy-v2]"
CENTRAL_PINNED = ("[self-hosted, nb-ctl]", "[self-hosted, nb-ci]", DEPLOY_V2, "[self-hosted, nb-untrusted]",
                  "[self-hosted, nb-ci, nb-size-s]")     # small class: deploy.yml fetch/security (Pulse b4a3b772)
# nb-pool: label on Contabo runner-vm + burst runners; the only burst lane since Phase 6 step 7 dropped lane-burst.
LANES = {'["self-hosted","nb-ci"]', '["self-hosted","nb-pool"]'}
# Jobs that still hold deploy keys off nb-deploy-v2, or still build in the same job. Shrink this list, never grow it.
# Steps 5/6 split the legacy repo deploys (vite-mfe/backend/nextjs/prod) and moved rollback; what is left is not a
# legacy repo deploy, or has its own migration (listed in the step 5/6 PR):
LEGACY_KEY_JOBS = {
    ("neonbee-deploy-preview.yml", "build-deploy"),     # preview builds PR branches; own split with the preview slots
    ("neonbee-ha-bootstrap.yml", "bootstrap"),          # owner-run HA ops: no repo code, moves with step 7
    ("neonbee-ha-env-patch.yml", "patch"),              # owner-run HA ops: no repo code, moves with step 7
    ("neonbee-ha-parity-check.yml", "parity"),          # owner-run HA ops: no repo code, moves with step 7
    ("neonbee-ha-populate.yml", "populate"),            # owner-run HA ops: no repo code, moves with step 7
    ("neonbee-preview-teardown.yml", "teardown"),       # preview slot ops: no repo code, moves with the preview split
    ("neonbee-tools-provision.yml", "nginx"),           # tools VM provisioning: no repo code, moves with step 7
    ("preview-reconcile.yml", "reconcile"),             # preview slot ops: no repo code, moves with the preview split
}
# Phase 6 steps 5/6: legacy reusable deploys split into build-deploy (routed nb-ci lane, builds, uploads one artifact,
# no deploy keys) + ship (nb-deploy-v2, downloads it, rsync/pm2/nginx/CF purge, no repo code).
SPLIT = ("neonbee-deploy-vite-mfe.yml", "neonbee-deploy-backend.yml", "neonbee-deploy-nextjs.yml",
         "neonbee-deploy-prod.yml")
# a reusable workflow's ship job runs only for these caller events (never a pull request)
SHIP_EVENTS = "contains(fromJSON('[\"push\",\"workflow_dispatch\",\"repository_dispatch\"]'), github.event_name)"
KEY_RE = re.compile(r"secrets\.[A-Z0-9_]*SSH[A-Z0-9_]*|ssh-agent|PROD_SERVER_IP")
# repo code: a package manager, or node running a file (node -p process.versions.* = the ABI probe, no repo file)
REPO_CODE_RE = re.compile(r"\b(npm|npx|yarn|pnpm)\b|(?:^[ \t]*|[;&|(][ \t]*|\$\([ \t]*)node\s+(?!-p process\.versions\.)", re.M)
PR_TRIGGERS = ("pull_request", "pull_request_target", "workflow_call", "issue_comment", "merge_group")


def local_code(text):
    """Job text minus what runs on the target VM, not on the runner: heredoc bodies fed to ssh, quoted ssh command
    strings, and _REMOTE_* scripts (env values copied to the VM and run there)."""
    lines, out, i = text.split("\n"), [], 0
    quoted = r"\"(?:\\.|[^\"\\])*\"|'[^']*'"
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^( *)_REMOTE_[A-Z0-9_]*: [|>]", line)
        if m:
            i += 1
            while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > len(m.group(1))):
                i += 1
            continue
        if re.search(r"\bssh\b", line) and not line.lstrip().startswith("#"):
            h = re.search(r"<<-?\s*['\"]?([A-Za-z_]+)['\"]?", line)
            if h:
                out.append(re.sub(quoted, '""', line))
                i += 1
                while i < len(lines) and lines[i].strip() != h.group(1):
                    i += 1
                i += 1
                continue
            joined = line
            while len(re.findall(r'(?<!\\)"', joined)) % 2 and i + 1 < len(lines):
                i += 1
                joined += "\n" + lines[i]
            out.append(re.sub(quoted, '""', joined))
            i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def job_named(path, name):
    return dict(jobs_of(path))[name]


def route_text(path):
    """Workflow text plus the shared route action it calls (the lane script lives in .github/actions/nb-route)."""
    text = open(path).read()
    if '.github/actions/nb-route@' in text:
        text += open(os.path.join(ROOT, '.github', 'actions', 'nb-route', 'action.yml')).read()
    return text


def jobs_of(path):
    """(name, text) per job of a workflow (2-space job keys under `jobs:`)."""
    text = open(path).read()
    m = re.search(r"\njobs:\n", text)
    if not m:
        return []
    return [(j.strip().split(":")[0], j) for j in re.split(r"\n(?=  [A-Za-z0-9_-]+:\n)", text[m.end() - 1:]) if j.strip()]


def triggers(path):
    """Top-level event names of a workflow's `on:` block."""
    text = open(path).read()
    m = re.search(r"\non:[ \t]*(\[[^\]]*\]|[^\s#]+)?[ \t]*\n((?:  .*\n|[ \t]*\n)*)", text)
    if not m:
        return set()
    if m.group(1):
        return {x.strip() for x in m.group(1).strip("[]").split(",") if x.strip()}
    return set(re.findall(r"^  ([a-z_]+):", m.group(2), re.M))


def runs_on(path):
    with open(path) as f:
        return re.findall(r"runs-on: (.*)", f.read())


class GivenTheOrgWorkflows(unittest.TestCase):
    def test_when_a_job_picks_a_runner_then_it_targets_the_runner_vm_label(self):
        for path in WORKFLOWS:
            name = os.path.basename(path)
            if name in EVERY_RUNNER:
                continue
            for target in runs_on(path):
                with self.subTest(workflow=name):
                    self.assertIn(target.strip(), (RUNNER_VM, CTL, ROUTER, ROUTED, FROM_CALLER, DEPLOY)
                                  + (CENTRAL_PINNED if name in ('deploy.yml', 'gate.yml') else ())
                                  + ((DEPLOY_V2,) if name in SPLIT + ("neonbee-rollback.yml",) else ()))

    def test_given_the_e2_micro_controller_then_only_the_central_gate_and_deploy_jobs_may_run_on_nb_ctl(self):
        # 2026-12-11 14:00Z: load 15, 424 MB swap, 60-min route queue with ~5 repos' route/notify on nb-ctl
        on_ctl = sorted(os.path.basename(p) for p in WORKFLOWS if CTL in open(p).read())
        self.assertEqual(on_ctl, ["deploy.yml", "gate.yml"])

    def test_when_a_job_is_routed_then_its_workflow_has_a_route_job_on_nb_route_not_the_controller(self):
        for path in WORKFLOWS:
            text = open(path).read()
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                self.assertRegex(text, r"\n  route:\n(?:    .*\n)*?    runs-on: \[self-hosted, nb-route\]\n")

    def test_when_a_job_is_routed_then_it_needs_the_route_job_directly(self):
        for path in WORKFLOWS:
            text = open(path).read()
            for job in re.split(r"\n(?=  [A-Za-z0-9_-]+:\n)", text):
                if ROUTED in job:
                    with self.subTest(workflow=os.path.basename(path), job=job.split(":")[0].strip()):
                        self.assertRegex(job, r"\n    needs: \[route(, [^\]]+)?\]")

    def test_when_the_router_picks_a_lane_then_it_is_nb_ci_or_the_shared_burst_pool(self):
        for path in WORKFLOWS:
            text = route_text(path)
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                self.assertEqual(set(re.findall(r"lane='(\[[^']*\])'", text)), LANES)

    def test_given_a_rerun_or_a_failed_previous_run_then_the_router_keeps_contabo(self):
        for path in WORKFLOWS:
            text = route_text(path)
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                self.assertIn('elif [ "$ATTEMPT" != 1 ]; then why="re-run attempt $ATTEMPT"', text)
                self.assertIn('failure) why="previous run of this workflow on $BRANCH failed"', text)
                self.assertIn("lane='[\"self-hosted\",\"nb-ci\"]'; why=\"NB_BURST", text)   # the one default lane
                self.assertNotIn('CI_MODE', text)                                            # no mode switch (step 8)

    def test_given_nb_burst_batch_then_every_run_goes_to_the_shared_pool_and_lane_burst_is_gone(self):
        for path in WORKFLOWS:
            text = route_text(path)
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                batch = text.index('elif [ "${MODE:-off}" = batch ]; then lane=\'["self-hosted","nb-pool"]\'')
                self.assertLess(batch, text.index('elif [ "$ATTEMPT" != 1 ]'))
                self.assertNotIn('lane-burst', text)
                self.assertNotIn('lane-dev', text)
                self.assertNotIn('lane-prod', text)

    def test_given_the_run_history_cannot_be_read_then_the_router_keeps_contabo(self):
        for path in WORKFLOWS:
            text = route_text(path)
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                self.assertIn('unknown) why="run history unavailable - staying on Contabo"', text)

    def test_when_the_router_reads_run_history_then_it_resolves_the_caller_workflow_from_this_run(self):
        for path in WORKFLOWS:
            text = route_text(path)
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                self.assertIn('"$api/runs/$GITHUB_RUN_ID"', text)
                self.assertIn('.workflow_id', text)
                self.assertNotIn('${{ github.workflow_ref }}', text)

    def test_when_a_caller_grants_no_permissions_then_the_router_asks_for_none(self):
        for path in WORKFLOWS:
            text = open(path).read()
            if ROUTED not in text:
                continue
            with self.subTest(workflow=os.path.basename(path)):
                route = re.search(r"\n  route:\n((?:    .*\n|\n)*)", text).group(1)
                self.assertNotIn("permissions:", route)  # extra scopes → startup_failure in callers

    def test_when_a_job_picks_a_runner_then_it_never_uses_the_shared_contabo_label(self):
        for path in WORKFLOWS:
            with self.subTest(workflow=os.path.basename(path)):
                self.assertNotIn("contabo", " ".join(runs_on(path)))



class GivenTheDeployKeys(unittest.TestCase):
    """Design 3.3: deploy keys never meet repo code, and never a pull request."""

    def test_given_a_job_holding_deploy_keys_then_it_runs_on_the_deploy_runner(self):
        seen = set()
        for path in WORKFLOWS:
            name = os.path.basename(path)
            for job, text in jobs_of(path):
                if not KEY_RE.search(text):
                    continue
                seen.add((name, job))
                if (name, job) in LEGACY_KEY_JOBS:
                    continue
                with self.subTest(workflow=name, job=job):
                    self.assertEqual(re.findall(r"\n    runs-on: (.*)", text)[:1], [DEPLOY_V2])
        self.assertIn(("deploy.yml", "deploy"), seen)
        # the allowlist only shrinks: an entry that no longer holds keys must be removed
        self.assertEqual(LEGACY_KEY_JOBS - seen, set())

    def test_given_a_job_on_the_deploy_runner_then_it_runs_no_repo_code(self):
        found = 0
        for path in WORKFLOWS:
            for job, text in jobs_of(path):
                if DEPLOY_V2 not in text:
                    continue
                found += 1
                code = local_code(text)
                with self.subTest(workflow=os.path.basename(path), job=job):
                    self.assertIsNone(REPO_CODE_RE.search(code), REPO_CODE_RE.search(code) and REPO_CODE_RE.search(code).group(0))
                    if "actions/checkout" in text:
                        self.assertIn("path: devops", text)    # only neonbee-devops itself, never the caller repo
                    self.assertNotIn("repository:", text)      # checks out only neonbee-devops itself (path: devops)
                    self.assertNotRegex(text, r"\bworking-directory: app\b")
        self.assertGreater(found, 0)

    def test_given_a_workflow_with_a_deploy_runner_job_then_no_pull_request_can_start_it(self):
        for path in WORKFLOWS:
            if DEPLOY_V2 not in open(path).read():
                continue
            with self.subTest(workflow=os.path.basename(path)):
                on = triggers(path)
                self.assertTrue(on)
                if on == {"workflow_call"}:
                    # reusable (legacy split): the caller's event decides, so every deploy-runner job filters it
                    for job, text in jobs_of(path):
                        if DEPLOY_V2 in text:
                            self.assertIn(SHIP_EVENTS, re.search(r"\n    if: (.*)", text).group(1), job)
                    continue
                self.assertEqual(on & set(PR_TRIGGERS), set())
                self.assertLessEqual(on, {"push", "repository_dispatch", "workflow_dispatch"})

    def test_given_the_repo_code_lane_then_it_never_holds_deploy_keys(self):
        for path in WORKFLOWS:
            for job, text in jobs_of(path):
                if re.search(r"\n    runs-on: \[self-hosted, nb-ci[\],]", text):
                    with self.subTest(workflow=os.path.basename(path), job=job):
                        self.assertIsNone(KEY_RE.search(text))

    def test_given_a_remote_command_then_only_the_runner_side_counts_as_repo_code(self):
        job = ('      - run: |\n          ssh root@$IP "cd /x && npm install --omit=dev"\n'
               '          ssh root@$IP "bash -s" << \'EOS\'\n            node -e 1\n          EOS\n'
               '        env:\n          _REMOTE_DEPLOY: |\n            npm start\n          OTHER: 1\n')
        self.assertIsNone(REPO_CODE_RE.search(local_code(job)))
        self.assertIn("OTHER: 1", local_code(job))
        self.assertIsNotNone(REPO_CODE_RE.search(local_code(job + "          npm run build\n")))

    def test_given_the_router_then_it_never_routes_to_a_deploy_label(self):
        action = open(os.path.join(ROOT, ".github", "actions", "nb-route", "action.yml")).read()
        self.assertNotRegex(action, r"lane='[^']*nb-deploy")

    def test_given_the_vm_classes_then_none_carries_the_deploy_runner_label(self):
        import json
        cfg = json.load(open(os.path.join(ROOT, "ci", "runner-labels.json")))
        for c in cfg["classes"]:
            with self.subTest(cls=c["name"]):
                self.assertNotIn("nb-deploy-v2", [x.lower() for x in c["labels"]])
        self.assertIn("nb-deploy-v2", cfg["ci_labels"])
        self.assertIn("nb-ci", cfg["ci_labels"])
        self.assertNotIn("nb-deploy-v2", (cfg.get("fallback") or {}).get("labels") or [])


if __name__ == "__main__":
    unittest.main()


class GivenLegacyOverflowCost(unittest.TestCase):
    """Phase 6 review: jobs that ran on runner-vm must not now overflow to the one-job-per-VM c2d-highcpu-8 gate class."""
    sys.path.insert(0, os.path.join(ROOT, "runner", "controller"))
    import nbci_logic as L
    CLASSES = json.load(open(os.path.join(ROOT, "ci", "runner-labels.json")))["classes"]

    def test_given_a_former_runner_vm_job_when_routed_in_legacy_mode_then_it_resolves_to_the_packed_legacy_class(self):
        self.assertEqual(self.L.class_for(["self-hosted", "nb-ci", "runner-vm"], self.CLASSES)["name"], "legacy")

    def test_given_an_explicit_nb_auto_job_then_it_still_resolves_to_the_gate_class(self):
        self.assertEqual(self.L.class_for(["self-hosted", "nb-auto"], self.CLASSES)["name"], "gate")   # only an explicit nb-auto ask

    def test_given_a_plain_nb_ci_job_then_it_overflows_to_the_packed_class_not_the_one_job_per_vm_gate_class(self):
        for labels in (["self-hosted", "nb-ci"], ["self-hosted", "Linux", "X64", "nb-ci"], ["self-hosted", "nb-ci", "contabo"]):
            with self.subTest(labels=labels):
                c = self.L.class_for(labels, self.CLASSES)
                self.assertEqual(c["name"], "legacy")
                self.assertGreater(c["slots"], 1)
        self.assertEqual(self.L.class_for(["self-hosted", "nb-ci", "nb-size-s"], self.CLASSES)["name"], "small")
        self.assertEqual(self.L.class_for(["self-hosted", "nb-ci", "nb-size-l"], self.CLASSES)["name"], "large")

    def test_given_the_default_lane_then_the_route_action_emits_nb_ci_and_no_mode_switch(self):
        action = open(os.path.join(ROOT, ".github", "actions", "nb-route", "action.yml")).read()
        self.assertIn("""lane='["self-hosted","nb-ci"]'; why="NB_BURST""", action)
        self.assertNotIn('ci_mode', action)
        self.assertNotIn('runner-vm"]\'', action)

    def test_given_the_legacy_class_then_it_is_packed_spot_and_not_the_gate_machine(self):
        legacy = next(c for c in self.CLASSES if c["name"] == "legacy")
        self.assertGreater(legacy["slots"], 1)
        self.assertEqual(legacy["machine"], "e2-standard-8")


class GivenTheSplitLegacyDeploys(unittest.TestCase):
    """Phase 6 steps 5/6: build-deploy builds on nb-ci with no deploy keys; ship deploys its artifact on nb-deploy-v2."""

    def test_given_a_legacy_deploy_then_the_build_job_takes_the_routed_lane_and_holds_no_deploy_keys(self):
        for name in SPLIT:
            build = job_named(os.path.join(ROOT, ".github", "workflows", name), "build-deploy")
            with self.subTest(workflow=name):
                self.assertEqual(re.findall(r"\n    runs-on: (.*)", build), [ROUTED])
                self.assertIsNone(KEY_RE.search(build), KEY_RE.search(build) and KEY_RE.search(build).group(0))
                self.assertNotRegex(build, r"secrets\.(SERVER_IP|HA_VM_IP|STOREFRONT_PROD_IP)\b|known_hosts")
                self.assertNotIn("concurrency:", build)     # the deploy lock lives on ship

    def test_given_a_legacy_deploy_then_ship_deploys_exactly_the_tarball_build_saved_to_the_cache(self):
        # Hand-off = Actions cache (free 10 GB/repo), never artifact storage (org Free plan 500 MB quota): build saves
        # nb-ship.tgz under its own key, ship restores exactly that key and re-checks the sha256 from build's outputs.
        for name in SPLIT:
            path = os.path.join(ROOT, ".github", "workflows", name)
            build, ship = job_named(path, "build-deploy"), job_named(path, "ship")
            with self.subTest(workflow=name):
                self.assertRegex(build, r"uses: actions/cache/save@[^\n]*\n(?:        .*\n)*?          path: nb-ship\.tgz\n          key: \$\{\{ steps\.ho_ship\.outputs\.key \}\}")
                self.assertIn("ship_key: ${{ steps.ho_ship.outputs.key }}", build)
                self.assertIn("ship_sha: ${{ steps.ho_ship.outputs.sha }}", build)
                self.assertRegex(ship, r"uses: actions/cache/restore@[^\n]*\n        with:\n          path: nb-ship\.tgz\n          key: \$\{\{ needs\.build-deploy\.outputs\.ship_key \}\}\n          fail-on-cache-miss: true")
                self.assertIn("NB_HO_SHA: ${{ needs.build-deploy.outputs.ship_sha }}", ship)
                self.assertIn('sha256sum -c -', ship)
                for j in (build, ship):
                    self.assertNotRegex(j, r"actions/(upload|download)-artifact")
                self.assertEqual(re.findall(r"\n    runs-on: (.*)", ship), [DEPLOY_V2])
                self.assertRegex(ship, r"\n    needs: \[build-deploy\]\n")
                self.assertIn("needs.build-deploy.result == 'success'", ship)
                self.assertRegex(ship, r"\n    concurrency:\n      group: neonbee-")
                self.assertNotIn("actions/checkout", ship)
                self.assertNotIn("webfactory/ssh-agent", ship)
                self.assertNotIn("~/.ssh/known_hosts", ship)     # per-job known_hosts shim, like deploy.yml
                self.assertIn('UserKnownHostsFile="%s/known_hosts"', ship)

    def test_given_a_legacy_deploy_then_notify_still_reports_the_ship_result(self):
        for name in SPLIT:
            notify = job_named(os.path.join(ROOT, ".github", "workflows", name), "notify")
            with self.subTest(workflow=name):
                self.assertRegex(notify, r"\n    needs: \[[^\]]*build-deploy, ship\]")

    def test_given_the_rollback_then_it_runs_on_the_deploy_runner_without_repo_code(self):
        job = job_named(os.path.join(ROOT, ".github", "workflows", "neonbee-rollback.yml"), "rollback")
        self.assertEqual(re.findall(r"\n    runs-on: (.*)", job), [DEPLOY_V2])
        self.assertNotIn("~/.ssh/known_hosts", job)
        self.assertIsNone(REPO_CODE_RE.search(local_code(job)))

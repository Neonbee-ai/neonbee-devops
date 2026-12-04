# Phase 7 removal list and rollout blockers (2026-12-03)

Pulse b4a3b772. Companion to `ci-cd-final-plan-2026-12-01.md` and `ci-gap-audit-2026-12-01.md`. Data: `gh api` on 83 non-archived Neonbee-ai repos (workflow files, repo variables, repo-level secret names; no values read). Generated with the same extractor that produced `ci/policy.json` `deploy.services` in this PR.

## 0. Counts

| Group | Repos |
|---|---|
| Non-archived repos | 83 |
| Supported by central `deploy.yml` (dry-run rollout in this PR) | 57 (29 backend, 28 vite-mfe) |
| Unsupported deploy kind / target | 9 (2 backend, 6 nextjs, 1 vite-mfe) |
| No deploy caller (CI-only, no workflows, infra, tools) | 17 |

## 1. Rule: nothing below is deleted until it is live

Phase 7 order per repo: (a) owner sets `deploy.mode=live`, repo in `live_repos`, `services.<repo>.old_deploy_disabled=true`; (b) one successful live central deploy on develop, then on main; (c) only then the per-repo PR below. Phase 5 keeps the old workflows until then (plan, Rollback). No PR is opened in a module repo from this task.

## 2. Central deploy inputs and blockers common to ALL supported repos

These values exist in the old caller `with:`; central `deploy.yml` now models most of them (status below, PR central-deploy-inputs):

| Central deploy input | Repos | Status |
|---|---|---|
| qa/staging port and root | 29 BE / 28 FE | Implemented (policy `qa` entries; qa is not a central branch and never live) |
| extra_env + extra_env_secrets | 29 | Implemented; module-only secrets in `central-deploy-module-secrets.md` block live |
| cf_purge_urls | 28 | Implemented (prod, soft) |
| pm2_instances / pm2_max_memory | 29 | Implemented (old defaults dev 1/400M, prod 2/500M) |
| publish_swagger | 9 | Implemented (prod, soft) |
| is_mfe=false | 3 | Not modelled (remoteEntry check) |
| FE `VITE_SUPABASE_*` build secrets, HA standby | all | Not modelled (build job holds no secrets by design; central ships to one VM) |

**Rollout split.** `deploy.central_pilot` = batch 1 (10 repos: help-fe, maintenance-be, mobility-be, sign-be, insight-be, platform-help-be, platform-help-fe, insight-fe, timesheet-fe, signal-fe). The other 47 are in `deploy.central_planned` (data only, never dispatched; resolve refuses them) and move to `central_pilot` in later batches.

Also common blockers:

1. **Secrets scope.** The central run executes in `neonbee-devops`, so only org secrets and devops-repo secrets are visible. 66 repos hold repo-level secrets (per repo in section 3); those that are NOT in the org list (module keys such as `*_INTERNAL_KEY`, `OPENAI_API_KEY`, `VAPID_*`, Firebase, Slack) must be moved to org level (or the devops repo) BEFORE live, or the central deploy writes an incomplete `.env`. Not deleted in Phase 7; migrated.
2. **Preview jobs share the deploy file.** `deploy.yml` in every repo also holds `preview` and `preview-teardown` jobs, plus `preview-teardown-on-merge.yml`. Central deploy has no preview path, so Phase 7 EDITS `deploy.yml` (drop the `deploy` job) instead of deleting it, until previews are central.
3. **AWS opt-in.** 60 repos carry the `deploy-aws` job (neonbee-deploy-s3-release) and 60 `NB_AWS_*` repo vars; central `deploy.yml` ships to the Dev/Prod VM only. Keep until the S3-release path is central (not planned in Phase 5).
4. **Gate not widened.** `gate.central_pilot` is unchanged (2 repos): widening it is not dry-run (it comments on PRs and refuses merges). Per-repo `pr-gate.yml` therefore stays; list below is for when the gate goes live.
5. **`NB_CI_MODE`/`NB_BURST` repo vars** shadow org values; removing them is safe now but changes nothing for central deploy.
6. **`is_shell`** (so360-shell-fe) needs the 40-min gate and shell packages build; not modelled.

## 3. Per-repo files to remove in Phase 7 (supported repos)

Legend: DEL = delete file; EDIT = remove only the named jobs (file keeps preview jobs); GATE = delete once central gate is live for that repo; KEEP = not covered by central deploy.

Standard set for every supported repo (all repos unless the next table says otherwise):

| File | Action | Condition |
|---|---|---|
| `.github/workflows/deploy.yml` | EDIT: drop job `deploy` (keep `preview`, `preview-teardown`) | central develop live |
| `.github/workflows/deploy-prod.yml` | DEL (jobs `deploy`, `deploy-aws`; keep deploy-aws until S3 path central) | central main live |
| `.github/workflows/pr-gate.yml` | GATE: DEL | central gate live for the repo |
| `.github/workflows/preview-teardown-on-merge.yml` | KEEP | preview not central |
| `.github/workflows/sync-secrets-aws.yml` | KEEP | AWS env sync, not deploy |

Exceptions and per-repo detail:

| Repo | Kind | Files present beyond standard | Repo vars to delete (shadow org / AWS) | Repo secrets duplicating org (delete) | Repo-only secrets (migrate to org first) |
|---|---|---|---|---|---|
| so360-accounting-be | backend | - | 9 | 32 | ACCOUNTING_INTERNAL_KEY, ACCOUNTING_INTERNAL_KEY_2, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, PEOPLE_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, VENDOR_BANK_ENC_KEY |
| so360-accounting-fe | vite-mfe | - | 9 (keep: NB_NPM_CACHE_BUCKET) | 26 | JWT_SECRET_PROD |
| so360-chat-be | backend | +ci.yml, +deploy-dev.yml | 9 | 36 | CHAT_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, INBOX_SERVICE_KEY, INTERNAL_SERVICE_KEY, NEURA_INTERNAL_KEY, PROD_VM_IP, SUBSCRIPTION_INTERNAL_KEY, WA_BRIDGE_MODULE |
| so360-chat-fe | vite-mfe | +ci.yml, +deploy-dev.yml | 9 | 12 | PROD_VM_IP |
| so360-client-portal-pwa | vite-mfe | - | 9 | 12 | - |
| so360-connect-be | backend | - | 9 | 18 | ACCOUNTING_INTERNAL_KEY, AWS_ACCESS_KEY_ID, AWS_ACCESS_KEY_ID_DEV, AWS_REGION, AWS_SECRET_ACCESS_KEY, AWS_SECRET_ACCESS_KEY_DEV, CONNECT_ENCRYPTION_KEY, CONNECT_INTERNAL_KEY, CONNECT_INTERNAL_KEYS, CORE_INTERNAL_KEY, CORE_PARTNER_INTERNAL_KEY, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, INVENTORY_INTERNAL_KEY, MARKETING_INTERNAL_KEY, NEURA_INTERNAL_KEY, SLACK_CLIENT_ID, SLACK_CLIENT_SECRET, SLACK_SIGNING_SECRET |
| so360-connect-fe | vite-mfe | - | 9 | 15 | - |
| so360-contentforge-be | backend | - | 9 | 17 | CONTENTFORGE_INTEGRATION_KEY, GEMINI_API_KEY, NEURA_INTERNAL_KEY, OPENAI_API_KEY |
| so360-core | backend | +copy-secret.yml, +verify-inbox-service-key.yml | 9 (keep: SO360_AUTH_BYPASS) | 46 | AWS_ACCESS_KEY_ID, AWS_REGION, AWS_SECRET_ACCESS_KEY, BRAND_KEY, CHANNEL_DELEGATION_SECRET, CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, ENCRYPTION_KEY_PROD, ENCRYPTION_KEY_STAGING, FAILURE_TICKETS_GH_TOKEN, FAILURE_TICKETS_PULSE_KEY, FIREBASE_SERVICE_ACCOUNT, FLOW_INTERNAL_KEY, INBOX_SERVICE_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, MARKETING_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, PLATFORM_OPS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, SUPPORT_INTERNAL_KEY, TICKETING_API_URL, TICKETING_INTERNAL_KEY |
| so360-crm-be | backend | +copy-secret.yml, +coverage-task-project-sync.yml | 9 | 32 | CHAT_INTERNAL_KEY, CONNECT_INTERNAL_KEY, CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, FORMS_INTERNAL_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, MAINTENANCE_INTERNAL_KEY, MARKETING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, PEOPLE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-crm-fe | vite-mfe | +coverage.yml | 9 | 15 | JWT_SECRET_PROD |
| so360-dailystore-admin-be | backend | - | 9 | 37 | CHANNEL_ENCRYPTION_KEY, CHAT_INTERNAL_KEY, CONNECT_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DAILYSTORE_INTERNAL_KEY, DAILYSTORE_PUBLIC_URL, FLOW_INTERNAL_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-dailystore-admin-fe | vite-mfe | - | 9 | 26 | JWT_SECRET_PROD |
| so360-documents-be | backend | - | 9 | 37 | DOCS_INTERNAL_SERVICE_KEY, INTERNAL_SERVICE_KEY, NEURA_INTERNAL_KEY, PEOPLE_INTERNAL_KEY |
| so360-documents-fe | vite-mfe | - | 9 | 25 | - |
| so360-flow-be | backend | - | 9 | 32 | CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, FLOW_INTERNAL_KEY, INBOX_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, PEOPLE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-flow-fe | vite-mfe | - | 9 | 14 | JWT_SECRET_PROD |
| so360-folio-be | backend | - | 9 | 23 | DOCS_INTERNAL_SERVICE_KEY, NEURA_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-folio-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 14 | INTERNAL_TOOLS_VM |
| so360-forms-be | backend | - | 9 | 38 | CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, FLOW_INTERNAL_KEY, FORMS_INTERNAL_KEY, INBOX_SERVICE_KEY, JWT_SECRET_PROD, MARKETING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, SUPPORT_INTERNAL_KEY |
| so360-forms-fe | vite-mfe | - | 9 | 26 | JWT_SECRET_PROD |
| so360-fulfillment-be | backend | - | 9 | 33 | ACCOUNTING_INTERNAL_KEY, CHAT_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, FLOW_INTERNAL_KEY, FULFILLMENT_INTERNAL_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-fulfillment-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 26 | JWT_SECRET_PROD |
| so360-help-fe | vite-mfe | - | 9 (keep: NB_AFFECTED_TESTS, NB_PR_REUSE) | 13 | - |
| so360-inbox-be | backend | +copy-inbox-service-key.yml, +verify-inbox-service-key.yml | 9 | 33 | ACCOUNTING_INTERNAL_KEY, CHAT_INTERNAL_KEY, CONNECT_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DAILYSTORE_INTERNAL_KEY, DEV_REDIS_URL, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, FORMS_INTERNAL_KEY, FULFILLMENT_INTERNAL_KEY, INBOX_SERVICE_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, MANUFACTURING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, SUPPORT_INTERNAL_KEY |
| so360-inbox-fe | vite-mfe | - | 9 | 26 | JWT_SECRET_PROD |
| so360-insight-be | backend | - | 9 | 32 | CORE_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-insight-fe | vite-mfe | - | 9 | 14 | JWT_SECRET_PROD |
| so360-inventory-be | backend | +accounting-key-smoke.yml | 9 | 37 | ACCOUNTING_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, INTERNAL_SERVICE_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, MANUFACTURING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, VENDOR_BANK_ENC_KEY |
| so360-inventory-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 14 | JWT_SECRET_PROD |
| so360-lumen-be | backend | - | 9 | 17 | DATAFORSEO_LOGIN, DATAFORSEO_PASSWORD, FIRECRAWL_API_KEY, GEMINI_API_KEY, LUMEN_INTEGRATION_KEY, LUMEN_SITE_RENDER_KEY, NEURA_INTERNAL_KEY, OPENAI_API_KEY, REVALIDATE_SECRET |
| so360-maintenance-be | backend | - | 9 | 23 | DOCS_INTERNAL_SERVICE_KEY, MAINTENANCE_INTERNAL_KEY |
| so360-maintenance-fe | vite-mfe | - | 9 | 14 | - |
| so360-manufacturing-be | backend | - | 9 | 32 | CHAT_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, INVENTORY_INTERNAL_KEY, JWT_SECRET_PROD, MANUFACTURING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-manufacturing-fe | vite-mfe | - | 9 | 26 | JWT_SECRET_PROD |
| so360-marketing-be | backend | - | 9 | 25 | CONNECT_INTERNAL_KEY, CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, FLOW_INTERNAL_KEY, INBOX_SERVICE_KEY, INTERNAL_SERVICE_KEY, MARKETING_INTERNAL_KEY, MARKETING_TRACKING_SECRET, NEURA_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-marketing-fe | vite-mfe | - | 9 | 21 | - |
| so360-mobility-be | backend | - | 2 | 24 | SUBSCRIPTION_INTERNAL_KEY |
| so360-neura-be | backend | +catalog-drift.yml, +catalog-regen.yml | 9 | 33 | ANTHROPIC_API_KEY, ANTHROPIC_API_KEY_DEV, CONNECT_INTERNAL_KEY, CONTENTFORGE_INTEGRATION_KEY, CORE_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, ENCRYPTION_KEY_PROD, ENCRYPTION_KEY_STAGING, GEMINI_API_KEY, INBOX_SERVICE_KEY, JWT_SECRET_PROD, LUMEN_INTEGRATION_KEY, MCP_CONFIRM_TOKEN_SECRET, MCP_OAUTH_ENC_KEY, NEURA_INTERNAL_KEY, NEURA_INTERNAL_KEY_2, OPENAI_API_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-neura-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 26 | JWT_SECRET_PROD |
| so360-people-connect-be | backend | - | 9 | 32 | FLOW_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, PAYROLL_ENCRYPTION_KEY, PEOPLE_INTERNAL_KEY, PEOPLE_INTERNAL_KEY_2, SUBSCRIPTION_INTERNAL_KEY |
| so360-people-connect-fe | vite-mfe | - | 9 | 24 | JWT_SECRET_PROD |
| so360-platform-help-be | backend | - | 9 | 13 | CORE_INTERNAL_KEY, NEURA_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-platform-help-fe | vite-mfe | - | 9 | 14 | - |
| so360-projects-be | backend | +coverage.yml | 9 | 43 | CHAT_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, JWT_SECRET_PROD, MAINTENANCE_INTERNAL_KEY, MANUFACTURING_INTERNAL_KEY, NEURA_INTERNAL_KEY, PEOPLE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, SUPPORT_WEBHOOK_SECRET, TICKETING_API_URL |
| so360-projects-fe | vite-mfe | +preview.yml | 9 (keep: NB_AQA_BUNDLE) | 26 | JWT_SECRET_PROD |
| so360-sign-be | backend | - | 9 | 37 | INBOX_SERVICE_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-sign-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 25 | - |
| so360-sign-public-fe | vite-mfe | - | 9 | 12 | INTERNAL_TOOLS_VM |
| so360-signal-be | backend | - | 9 | 15 | CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, NEURA_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, SIGNAL_RULES_SWEEP, SUBSCRIPTION_INTERNAL_KEY |
| so360-signal-fe | vite-mfe | - | 9 | 15 | - |
| so360-sso-fe | vite-mfe | - | 9 | 27 | JWT_SECRET_PROD |
| so360-subscription-be | backend | - | 9 (keep: SO360_AUTH_BYPASS) | 33 | COMPENSATION_ENCRYPTION_KEY, CORE_INTERNAL_KEY, ENCRYPTION_KEY_PROD, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, STOREFRONT_INTERNAL_OPS_KEY_PROD, STOREFRONT_JWT_SECRET_PROD, SUBSCRIPTION_INTERNAL_KEY |
| so360-support-be | backend | +copy-secret.yml | 9 | 32 | CORE_INTERNAL_KEY, CRM_SYNC_INTERNAL_KEY, DOCS_INTERNAL_SERVICE_KEY, FLOW_INTERNAL_KEY, JWT_SECRET_PROD, MAINTENANCE_INTERNAL_KEY, NEURA_INTERNAL_KEY, PARTNER_RESOLVE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY, SUPPORT_INTERNAL_KEY |
| so360-support-fe | vite-mfe | - | 9 (keep: NB_AQA_BUNDLE) | 26 | JWT_SECRET_PROD |
| so360-timesheet-be | backend | - | 9 | 32 | FLOW_INTERNAL_KEY, JWT_SECRET_PROD, NEURA_INTERNAL_KEY, PEOPLE_INTERNAL_KEY, PROJECTS_INTERNAL_KEY, SUBSCRIPTION_INTERNAL_KEY |
| so360-timesheet-fe | vite-mfe | - | 9 | 26 | JWT_SECRET_PROD |

Per-repo vars deleted = `NB_BURST`, `NB_CI_MODE`, `NB_AWS_*`, `NB_RELEASE_BUCKET`, `NB_DEPLOY_TARGETS` (move AWS ones to org level first; plan Phase 2/7). Duplicating secrets = repo secret whose name also exists at org level (org list: 63 names; shadows the org value and goes stale).

## 4. Unsupported by central deploy.yml (do not add to `services`)

| Repo | Kind | Missing in central deploy |
|---|---|---|
| neonbee-website | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()); prod target_vm=internal (central deploys only the prod VM / standard dev VM) |
| so360-command | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()); needs exactly 1 dev + 1 prod caller (dev=1 prod=0) |
| so360-command-be | backend | prod target_vm=internal (central deploys only the prod VM / standard dev VM) |
| so360-mobility-pwa | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()) |
| so360-partner-portal-fe | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()) |
| so360-shell-fe | vite-mfe | needs exactly 1 dev + 1 prod caller (dev=1 prod=2); is_shell shell host (40-min gate, 4 workers, shell packages build; not modelled); is_shell shell host |
| so360-storefront-api | backend | prod target_vm=storefront (central deploys only the prod VM / standard dev VM) |
| so360-storefront-web-fe | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()); prod target_vm=storefront (central deploys only the prod VM / standard dev VM) |
| so360-tools-fe | nextjs | kind nextjs: central deploy.yml supports only backend and vite-mfe (no standalone/.next layout, no nextjs stage()) |

Other unsupported shapes (from the gap audit, not deploy callers): S3-release-only AWS path (60 stubs, see blocker 3); PHP plugin `so360-woocommerce-sync` (own `ci.yml`, no deploy caller); Chrome extensions `neonbee-linkedin-extension`, `neonbee-whatsapp-extension` (own ci + codeql); `so360-crew-mobile` (own `deploy.yml`, mobile build); `so360-coverage` (366-line own deploy); `so360-e2e-tests`, `so360-workspace`, `so360-privacy-mask`, `moonhive-infra-bootstrap` (CI/cron only); `neonbee-devops`, `neonbee-qa` (central CI itself).

Nextjs needs: a `nextjs` branch in `layout()`/`stage()` (standalone `.next` + `public`), pm2 start of `server.js`, port per branch, `standalone` flag; so360-command is standalone Super Admin (dev caller only; prod uses its own fat `deploy-prod.yml`). Non-`prod` `target_vm` (internal, storefront) needs a host lookup beyond `SERVER_IP`/`PROD_SERVER_IP`.

## 5. Repos with no deploy caller (17)

`so360-accounting`, `so360-projects`, `so360-people-connect`, `so360-neura`, `so360-forms`, `moonhive-infra-bootstrap`, `neonbee-linkedin-extension`, `so360-coverage`, `so360-e2e-tests`, `neonbee-devops`, `so360-workspace`, `so360-crew-mobile`, `so360-woocommerce-sync`, `platform-failures`, `so360-privacy-mask`, `neonbee-whatsapp-extension`, `neonbee-qa`

Of these, 6 have no workflows at all (`platform-failures`, `so360-accounting`, `so360-forms`, `so360-neura`, `so360-people-connect`, `so360-projects`): they have no deploy path to migrate; they need a decision (exempt vs new central service), not a removal.

## 6. Global removals (once central deploy + gate are live everywhere)

- Org: stale secrets `CONTABO_SSH_KEY`, `DIGITALOCEAN_SSH_KEY`, `DO_SPACES_*` (also repo copies in 65 / 65 / 7 repos), after confirming unused.
- Repo vars: `NB_BURST` (83), `NB_CI_MODE` (set org default first), `NB_AWS_*` x60 (to org).
- Devops: the six reusable deploy workflows (`neonbee-deploy-backend|vite-mfe|nextjs|prod`) only after the unsupported repos (nextjs, internal/storefront targets, shell) have a central path; `route` dedupe (6 copies) is Phase 2.
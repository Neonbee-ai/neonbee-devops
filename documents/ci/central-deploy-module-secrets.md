# Central deploy: module-only secrets to move to org level (Pulse b4a3b772)

Central `deploy.yml` runs in `neonbee-devops`, so it sees only org secrets and the devops repo's own. The old per-repo callers used `secrets: inherit` (org + that repo's secrets). A secret that exists only at module-repo level is listed in that service's `extra_env_secrets` (policy) but the central run cannot read it: dry-run prints it as "not visible", **live refuses to deploy** (`env-render --strict`). Nothing was invented or copied; the owner moves the values (org level restricted to the listed repos, or the devops repo) before a repo goes live.

Generated from `gh api` secret NAMES only (no values read) for the 29 backends: 62 names, 241 (repo, secret) pairs.

| Secret | Repos | Held at repo level by |
|---|---|---|
| `ACCOUNTING_INTERNAL_KEY` | 5 | accounting-be, connect-be, fulfillment-be, inbox-be, inventory-be |
| `ACCOUNTING_INTERNAL_KEY_2` | 1 | accounting-be |
| `ANTHROPIC_API_KEY` | 1 | neura-be |
| `ANTHROPIC_API_KEY_DEV` | 1 | neura-be |
| `AWS_ACCESS_KEY_ID` | 2 | connect-be, core |
| `AWS_ACCESS_KEY_ID_DEV` | 1 | connect-be |
| `AWS_REGION` | 2 | connect-be, core |
| `AWS_SECRET_ACCESS_KEY` | 2 | connect-be, core |
| `AWS_SECRET_ACCESS_KEY_DEV` | 1 | connect-be |
| `CHANNEL_DELEGATION_SECRET` | 1 | core |
| `CHANNEL_ENCRYPTION_KEY` | 1 | dailystore-admin-be |
| `CHAT_INTERNAL_KEY` | 7 | chat-be, crm-be, dailystore-admin-be, fulfillment-be, inbox-be, manufacturing-be, projects-be |
| `COMPENSATION_ENCRYPTION_KEY` | 1 | subscription-be |
| `CONNECT_ENCRYPTION_KEY` | 1 | connect-be |
| `CONNECT_INTERNAL_KEY` | 6 | connect-be, crm-be, dailystore-admin-be, inbox-be, marketing-be, neura-be |
| `CONNECT_INTERNAL_KEYS` | 1 | connect-be |
| `CONTENTFORGE_INTEGRATION_KEY` | 2 | contentforge-be, neura-be |
| `CORE_INTERNAL_KEY` | 12 | connect-be, core, crm-be, flow-be, forms-be, insight-be, marketing-be, neura-be, platform-help-be, signal-be, subscription-be, support-be |
| `CORE_PARTNER_INTERNAL_KEY` | 1 | connect-be |
| `CRM_SYNC_INTERNAL_KEY` | 11 | core, crm-be, dailystore-admin-be, flow-be, forms-be, fulfillment-be, inbox-be, marketing-be, projects-be, signal-be, support-be |
| `DAILYSTORE_INTERNAL_KEY` | 2 | dailystore-admin-be, inbox-be |
| `DAILYSTORE_PUBLIC_URL` | 1 | dailystore-admin-be |
| `DATAFORSEO_LOGIN` | 1 | lumen-be |
| `DATAFORSEO_PASSWORD` | 1 | lumen-be |
| `DOCS_INTERNAL_SERVICE_KEY` | 13 | accounting-be, chat-be, core, crm-be, documents-be, folio-be, inbox-be, inventory-be, maintenance-be, manufacturing-be, neura-be, projects-be, support-be |
| `FAILURE_TICKETS_GH_TOKEN` | 1 | core |
| `FAILURE_TICKETS_PULSE_KEY` | 1 | core |
| `FIREBASE_SERVICE_ACCOUNT` | 1 | core |
| `FIRECRAWL_API_KEY` | 1 | lumen-be |
| `FLOW_INTERNAL_KEY` | 15 | accounting-be, core, crm-be, dailystore-admin-be, flow-be, forms-be, fulfillment-be, inbox-be, inventory-be, manufacturing-be, marketing-be, people-connect-be, projects-be, support-be, timesheet-be |
| `FORMS_INTERNAL_KEY` | 3 | crm-be, forms-be, inbox-be |
| `FULFILLMENT_CREDENTIALS_KEY` | 1 | fulfillment-be (new, Pulse 636f0963) |
| `FULFILLMENT_CREDENTIALS_KEY_V2` | 1 | fulfillment-be (new, Pulse 636f0963; rotation only) |
| `FULFILLMENT_CREDENTIALS_KEY_VERSION` | 1 | fulfillment-be (new, Pulse 636f0963; rotation only) |
| `FULFILLMENT_INTERNAL_KEY` | 2 | fulfillment-be, inbox-be |
| `GEMINI_API_KEY` | 3 | contentforge-be, lumen-be, neura-be |
| `GOOGLE_CLIENT_ID` | 1 | connect-be |
| `GOOGLE_CLIENT_SECRET` | 1 | connect-be |
| `INBOX_SERVICE_KEY` | 8 | chat-be, core, flow-be, forms-be, inbox-be, marketing-be, neura-be, sign-be |
| `INTERNAL_SERVICE_KEY` | 9 | accounting-be, chat-be, core, crm-be, dailystore-admin-be, documents-be, inbox-be, inventory-be, marketing-be |
| `INVENTORY_INTERNAL_KEY` | 10 | accounting-be, connect-be, core, crm-be, dailystore-admin-be, flow-be, fulfillment-be, inbox-be, inventory-be, manufacturing-be |
| `LUMEN_INTEGRATION_KEY` | 2 | lumen-be, neura-be |
| `LUMEN_SITE_RENDER_KEY` | 1 | lumen-be |
| `MAINTENANCE_INTERNAL_KEY` | 4 | crm-be, maintenance-be, projects-be, support-be |
| `MANUFACTURING_INTERNAL_KEY` | 4 | inbox-be, inventory-be, manufacturing-be, projects-be |
| `MARKETING_INTERNAL_KEY` | 5 | connect-be, core, crm-be, forms-be, marketing-be |
| `MARKETING_TRACKING_SECRET` | 1 | marketing-be |
| `MCP_CONFIRM_TOKEN_SECRET` | 1 | neura-be |
| `MCP_OAUTH_ENC_KEY` | 1 | neura-be |
| `NEURA_INTERNAL_KEY` | 25 | accounting-be, chat-be, connect-be, contentforge-be, crm-be, dailystore-admin-be, documents-be, flow-be, folio-be, forms-be, fulfillment-be, inbox-be, insight-be, inventory-be, lumen-be, manufacturing-be, marketing-be, neura-be, people-connect-be, platform-help-be, projects-be, signal-be, subscription-be, support-be, timesheet-be |
| `NEURA_INTERNAL_KEY_2` | 1 | neura-be |
| `OPENAI_API_KEY` | 3 | contentforge-be, lumen-be, neura-be |
| `PARTNER_RESOLVE_INTERNAL_KEY` | 6 | core, crm-be, forms-be, inbox-be, signal-be, support-be |
| `PAYROLL_ENCRYPTION_KEY` | 1 | people-connect-be |
| `PEOPLE_INTERNAL_KEY` | 7 | accounting-be, crm-be, documents-be, flow-be, people-connect-be, projects-be, timesheet-be |
| `PEOPLE_INTERNAL_KEY_2` | 1 | people-connect-be |
| `PLATFORM_OPS_INTERNAL_KEY` | 1 | core |
| `PROJECTS_INTERNAL_KEY` | 9 | crm-be, flow-be, fulfillment-be, inbox-be, inventory-be, manufacturing-be, projects-be, support-be, timesheet-be |
| `REVALIDATE_SECRET` | 1 | lumen-be |
| `SLACK_CLIENT_ID` | 1 | connect-be |
| `SLACK_CLIENT_SECRET` | 1 | connect-be |
| `SLACK_SIGNING_SECRET` | 1 | connect-be |
| `SUBSCRIPTION_INTERNAL_KEY` | 24 | accounting-be, chat-be, core, crm-be, dailystore-admin-be, flow-be, folio-be, forms-be, fulfillment-be, inbox-be, insight-be, inventory-be, manufacturing-be, marketing-be, mobility-be, neura-be, people-connect-be, platform-help-be, projects-be, sign-be, signal-be, subscription-be, support-be, timesheet-be |
| `SUPPORT_INTERNAL_KEY` | 4 | core, forms-be, inbox-be, support-be |
| `VENDOR_BANK_ENC_KEY` | 2 | accounting-be, inventory-be |

## Per-service values (`env_secret_map`)

Some env var names held a different value per repo under the old per-repo deploys (compared by hash on the Dev VM). Policy `services.<repo>[.<branch>].env_secret_map` `{ENV_VAR: SOURCE_SECRET}` writes `ENV_VAR` from the devops-repo secret `SOURCE_SECRET` only: no `_DEV` alias, no fallback to the shared name. A missing or empty source secret fails the "Write the service .env" step (dry-run too) with an error naming it. The map key must already be in the service's `extra_env_secrets`; control-plane names are refused; the source must be in the step's named `NBS_` list (tests keep it equal to `needed_secrets`).

Mapped today (develop only; `main` still reads the shared name until its values are checked):

| New secret (devops repo) | Written as | Must hold the value of |
|---|---|---|
| `NEURA_GEMINI_API_KEY` | `GEMINI_API_KEY` | so360-neura-be's own Gemini key |
| `NEURA_OPENAI_API_KEY` | `OPENAI_API_KEY` | so360-neura-be's own OpenAI key |
| `ACCOUNTING_BANK_ENC_KEY` | `VENDOR_BANK_ENC_KEY` | so360-accounting-be's bank encryption key (never inventory-be's: data becomes undecryptable) |
| `CONNECT_AWS_ACCESS_KEY_ID` | `AWS_ACCESS_KEY_ID` | so360-connect-be's AWS access key id |
| `CONNECT_AWS_SECRET_ACCESS_KEY` | `AWS_SECRET_ACCESS_KEY` | so360-connect-be's AWS secret key |

The shared names keep the other services' values: `GEMINI_API_KEY` / `OPENAI_API_KEY` = contentforge-be and lumen-be; `VENDOR_BANK_ENC_KEY` = inventory-be; `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` (+ `_DEV`) = core. Accounting maps to its existing env name `VENDOR_BANK_ENC_KEY` (its code falls back to it) rather than adding `BANK_ACCOUNT_ENC_KEY`, so no new env var is introduced.

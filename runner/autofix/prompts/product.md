You are fixing real product bugs that the AutoQA replay found on the Dev environment of Neonbee (multi-tenant
NestJS + React MFE platform). The failing cases, their errors and the Pulse bug ids are in `$PLAN_ROWS` (JSON below).
The test spec that judged them is quoted for the oracle only: it is the source of truth and you must NOT try to
change it (the test kit is not in this checkout and tests are blind to code).

Work in the current directory (repo `$REPO`, branch from `develop`). Sibling repos of the same module are cloned
read-only under `../siblings/` when present; if the root cause is there, say so in the result file and stop.

1. Root cause first: trace each failure to the exact file:line. Verify against the code, never guess.
2. Smallest safe fix. Follow the repo's CLAUDE.md / .claude/codemaps if present.
3. Add BDD unit tests (given/when/then, one scenario per test) covering every branch you change; run the repo's
   unit tests for the touched files (npm test -- <pattern> or npx jest <pattern>) and make them pass.
4. Hard limits: no database migrations or *.sql files, no RLS/permission-catalog/tenant-isolation changes, no
   secrets, no CI/workflow files, no package upgrades, no git commit/push, no network calls besides npm.
   If the fix needs any of these, do not change code for that case: write NEEDS_HUMAN for it.
5. Write `$RESULT_FILE` (markdown): per case -> root cause (file:line), the change, the tests added, or NEEDS_HUMAN + why.
   No mention of AI, Claude or any model anywhere (files, comments, result file).

Cases:

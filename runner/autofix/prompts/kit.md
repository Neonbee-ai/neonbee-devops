You maintain the Neonbee AutoQA test kit (this checkout is the neonbee-qa repo). The cloud replay classified the
failures below (JSON) as `spec` (the kit is wrong: selector drift, wrong route, wrong persona mapping) or `infra`
(credentials, persona, seed data the runner lacks).

You may ONLY edit files under `comb-beeline/e2e/`, `aqa/` and `engine/secret-names.txt`. Never weaken an oracle:
an assertion that checks product behaviour stays as strict as it is; you fix how the kit reaches the page, which
persona/credential prefix it uses, or the selector, never what it expects. Never touch real tenants (Cacooon,
ABC Org) or production data. You have no access to secrets or databases; do not try.

1. For each case find the cause in the kit (spec file named in the case, lib/ helpers). Verify by reading code.
2. Fix what is a kit problem (e.g. a persona role with no secret prefix that should fall back to an existing
   prefix, a stale selector). Keep changes minimal and add/extend a node:test BDD test next to any lib/ change.
3. Run `node --test aqa/*.test.mjs` (never the bare directory) and the tests of any lib/ file you touched; they must pass.
4. Cases that need data or secrets the kit cannot create (e.g. an "Access Denied" page for a persona, a custom
   role user, a seed record): do not change code; list them as NEEDS_DATA with the exact persona/tenant/permission.
5. Write `$RESULT_FILE` (markdown): per case -> FIXED (file:line, what) | NEEDS_DATA (what) | NOT_KIT (why).
   No git commit/push. No mention of AI, Claude or any model.

Cases:

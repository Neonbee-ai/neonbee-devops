# db-health

Workflow: `.github/workflows/db-health.yml`. Both jobs only read from Supabase (dev and prod, `config.json`).

| Job | When | Red + Teams alert on |
|---|---|---|
| `advisor` | daily, 03:40 UTC | any ERROR; WARN total above `advisor-baseline.json`; a project that could not be checked |
| `log-export` | every 6 h | an hour that could not be exported, is missing for more than 24 h, or is lost for good |

A missing token, HTTP 401 or HTTP 403 fails both jobs and names the secret (`SUPABASE_BACKUP_ACCESS_TOKEN`).

## Log export

    s3://neonbee-prod-db-backups/observe/logs/<prod|dev>/<source>/YYYY/MM/DD/HH.ndjson.gz
    s3://neonbee-prod-db-backups/observe/logs/<prod|dev>/_done/YYYY/MM/DD/HH.json      written last = hour complete

- Sources: `edge_logs`, `postgres_logs`, `auth_logs`, `auth_audit_logs`. One line per event: `{"id","ts","msg","attrs"}`.
- Hours are UTC. An hour is exported 2 h after it closed. Files are unique by `id`.
- Running again is safe: finished hours are skipped, unfinished ones are written again to the same keys. Hours from the last day
  are counted again and rewritten if late lines arrived (the bucket is versioned; read the current version).
- The first run starts 12 h back. After that every hour since the first one must exist.
- An hour Supabase no longer has (older than 6 days) fails every run until it is listed in `known-gaps.json` by a reviewed PR.
- Token-like query parameters (`token`, `apikey`, `password`, `code`, ...) are replaced by `[redacted]`. IP addresses, user ids, emails and
  PostgREST filters stay: treat the files as personal data.
- Size on 2026-12-25: prod about 2.9 M edge rows a day (about 6.7 GB before gzip), dev about 0.3 M.

Read one hour:

    aws s3 cp s3://neonbee-prod-db-backups/observe/logs/prod/edge_logs/2026/12/26/05.ndjson.gz - | gzip -dc | jq -c 'select(.attrs["response.status_code"]=="401")'

Retention: the bucket's default Object Lock (GOVERNANCE, 90 days, `infra/db-backup-bucket.yml`) keeps every file at least 90 days, and
no lifecycle rule in that template touches `observe/`, so files stay until someone adds one.

## Limits

- Nothing alerts when GitHub does not start the schedule at all; the next run that does start reports the missing hours.
- If Supabase shortens log retention below 6 days, prod reports it (an hour without edge logs is an error). Dev has quiet hours, so a
  lost dev hour can look like an empty one.
- The advisor endpoint is marked experimental by Supabase. An answer of a different shape fails the job.

Tests: `python3 -m unittest tests.test_db_health` (no network, no AWS).

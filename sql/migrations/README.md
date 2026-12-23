# Database Migrations (`padmy`)

Schema changes live in `sql/migrations/` as paired `*-up.sql` and `*-down.sql` files managed by `padmy`. The root `sql/00..04*.sql` files are the fresh-database bootstrap baseline.

## Everyday workflow

```bash
# Scaffold a new migration pair chained to the latest file
uv run padmy migrate new --sql-dir sql/migrations --author you@polarsen.io

# Verify header chain locally (also enforced in CI)
uv run padmy migrate verify-files --sql-dir sql/migrations

# Verify up -> down schema round-trip against a local Postgres database
uv run padmy migrate verify --sql-dir sql/migrations --schemas general,ai --db polarsen_test

# Apply / roll back via Polarsen CLI
uv run python -m polarsen db migrate-up
uv run python -m polarsen db migrate-down -n 1
```

Always set `SET LOCAL lock_timeout = '5s';` at the top and add `COMMENT ON` for every new or modified table, column, constraint, and index.

## Squashing migrations into `sql/` (every ~20 migrations)

Once `sql/migrations/` grows past **~20 applied migrations**, fold the older migrations back into the root declarative `sql/*.sql` files so fresh installs stay fast and readable:

1. **Precondition**: on every deployed environment (staging + prod), inspect the latest state per `file_id` and confirm every candidate migration is present with `migration_type = 'up'` (fail if any candidate `file_id` is missing or rolled back):
   ```sql
   SELECT DISTINCT ON (file_id) file_id, file_name, migration_type
   FROM public.migration
   ORDER BY file_id, id DESC;
   ```
2. **Fold into `sql/*.sql`**: apply the squashed DDL cleanly into the root `sql/00..04*.sql` files (keeping `COMMENT ON` and constraints aligned).
3. **Keep the latest `N` (e.g. 3–5) migrations**: delete the squashed `*-{up,down}.sql` pairs from `sql/migrations/` and clear `-- Prev-file:` on the oldest kept migration so `padmy migrate verify-files` stays valid.
4. **Prove equivalence**: build temporary Postgres databases for (a) a fresh `base` install (`base sql/` + all base migrations), (b) a fresh `head` install (`head sql/` + kept head migrations), and (c) an upgrade from an already-migrated `base` snapshot (`head` kept migrations applied via `polarsen db setup`). Dump `general` and `ai` with `padmy dump` and assert zero schema diff across all three (add `bin/squash-verify.sh` on the first squash).
5. **Re-verify**: run `padmy migrate verify-files`, `padmy migrate verify --schemas general,ai`, and `./bin/tests.sh`.

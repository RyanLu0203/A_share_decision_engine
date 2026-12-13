# PostgreSQL operational state

New local initialization uses PostgreSQL 17. The operational `state` schema owns the 15
schema-v7 registry tables, plus one backend ownership/schema-fingerprint metadata table.
CSMAR remains in the separate `csmar` schema. Immutable analytical Parquet/manifests and
DuckDB queries are unchanged; this migration grants no source, model or trading authority.

The optional [research warehouse](RESEARCH_WAREHOUSE.md) uses a separate
`research` schema in the same database. Back up its Bronze, Silver and Gold directories
alongside the database. `warehouse verify` replays these independent registrations.
They are outside the 15-table state migration and do not advance operational watermarks.

## Initialize or migrate

```bash
uv sync --locked --extra dev --extra lakehouse --extra etl --extra ml --extra events --extra api --extra postgres --no-editable --reinstall-package ashare-decision-engine
uv run --no-sync ashare-decision csmar start-db
```

For a new workspace, `ashare-decision init-local` initializes PostgreSQL and a private local
locator. An existing SQLite database is **not** silently claimed or overwritten by init.
For an existing **schema-v7** SQLite registry:

1. Stop all daily runners, schedulers and the local API process. SQLite locks cannot invalidate
   another process's already-open handle when its file is replaced. Do not migrate a busy app.
2. Run `uv run --no-sync ashare-decision migrate-state-postgres --writers-stopped`.
3. Inspect the receipt: all 15 table counts and typed row hashes must match the source. The
   command rejects foreign/corrupt schemas and nonempty conflicting PostgreSQL targets.
4. Run `uv run --no-sync ashare-decision doctor`; require `state.backend=postgresql`, schema 7,
   valid ownership, and empty schema/integrity errors. Restart the API/runners afterwards.

For pre-v7 files, make a consistent backup first, then explicitly upgrade the **offline legacy**
file with `init-local --backend sqlite-legacy`; validate it before migrating. This flag and
`connect_legacy_state_database` exist for offline compatibility/regression fixtures only.
Normal missing-state opens fail with an initialization instruction; they never create SQLite.
Only explicit offline legacy creation accepts a zero-byte file left by another legacy
initializer before its first schema write. Normal/read-only opens, runtime diagnostics and
migration do not accept an empty locator or fall back to SQLite. Nonempty malformed locators
remain rejected even by the offline creation entry point.

## Locator, backup and recovery

The configured `storage.state_db` path stays unchanged, preserving historical settings hashes
and snapshot identities. After cutover, even if its suffix is `.sqlite3`, the file contains
**JSON, not a database**: format `ashare.postgresql-state.v1`, local cluster root, schema,
its own absolute path and the retained backup path. It is mode 600. No host, password or DSN
is accepted. A malformed/relocated locator or unavailable PostgreSQL fails closed; neither
CLI nor API falls back to the backup. Moving the repository needs an explicit cluster/locator
relocation procedure; editing a path does not relocate PostgreSQL data.

Migration takes a SQLite write reservation, validates schema/ownership/integrity, creates a
consistent mode-600 backup in `.local/state-backups/`, then copies in a PostgreSQL transaction.
Every table is compared using sorted typed row hashes, including NULLs, floats, text and UTC
strings. Foreign keys are deferred only during copy and checked before commit. After committed
parity is rechecked, the legacy path is atomically replaced with the locator. No old backup is
deleted. A failure before activation leaves the old source in place; a committed matching PG
copy can be retried, but a conflicting copy is never overwritten automatically.

Back up the whole PostgreSQL database with `pg_dump --format=custom` to a private ignored
directory. Restore into a **separate empty database** with `pg_restore --no-owner`, compare all
state receipts, run the schema/integrity checks, and replay CSMAR batches. Physical page-level
integrity is not proved by the application's logical row/FK checks. Preserve manifest/Parquet
files alongside database backups or their references may not replay.

Rollback is deliberate, not automatic: stop writers first, retain a fresh PostgreSQL dump,
compare post-cutover changes, and restore a chosen legacy backup to a separate offline path.
Reverting the active state path can lose new PostgreSQL writes; require explicit authorization
and reconciliation before doing so. Never delete or overwrite the live cluster as a rollback.

## Transaction and constraint contract

- Registry SQL binds qmark parameters through psycopg; it never interpolates values.
- Explicit transactions roll back on failure and reject nesting. Writer transactions acquire
  a schema-scoped transaction advisory lock **before reads**, retaining compare-and-swap
  behavior. This is a cooperative app lock, not protection against arbitrary owner SQL.
- Whole-valued numeric columns have integrality/range checks (no integer-cast rounding);
  legacy REAL values use double precision. Exact canonical UTC strings and provenance IDs
  remain unchanged. Effective intervals compare exact microseconds.
- Native PK/FK/unique/check constraints cover canonical UTC, finite/ranged numbers, enums,
  hashes and cross-field lifecycle requirements. NULL health cannot satisfy terminal status.
- A code-DDL hash plus stored catalog fingerprint detects structural drift, including disabled
  FK triggers, constraints, columns/defaults, indexes, functions and RLS. Database-owner
  tampering with both schema and baseline is outside this single-user local trust boundary.
- API sessions set PostgreSQL's default transaction read-only setting. GETs do not create or
  migrate schemas, contact providers/models, or rerun factories. Existing artifact integrity
  and research-only controls still apply.

## Tests

`tests/test_postgres_state.py` uses unique disposable `state_test_<uuid>` schemas and synthetic
rows; it does not write real `state`/`csmar` tables. Coverage includes populated migration of
every table, backup parity, conflicting target and activation-failure recovery, no SQLite
fallback, read-only GETs, constraints/drift, rollback, concurrent writers, existing dataset
registry contracts and the actual rules-only daily chain with exact retry. PostgreSQL absence
is a failure, not a skip. CI routes only the test connection through `CSMAR_TEST_ADMIN_DSN`;
production code never uses that variable.

Primary references: [PostgreSQL transaction advisory locks](https://www.postgresql.org/docs/17/explicit-locking.html#ADVISORY-LOCKS),
[psycopg transactions](https://www.psycopg.org/psycopg3/docs/basic/transactions.html).

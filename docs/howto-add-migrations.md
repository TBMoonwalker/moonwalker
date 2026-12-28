# How to add and recover a schema migration

Every schema or data change that must apply to existing installations goes
through the ordered migration ledger — never through ad-hoc DDL. This guide
covers adding a `MigrationDefinition`, the invariants that keep recovery
crash-safe, and what to do when a migration fails.

Operator-facing retention of the ledger is in
[operations](operations.md#minimum-supported-version); the runner itself is
[infra/schema_migrations.py](../backend/service/infra/schema_migrations.py).

## Prerequisites

- Python environment with the backend requirements installed.
- A running test database or a scratch SQLite file (create a per-run unique
  directory first — `SCRATCH=$(mktemp -d) || exit 1` — then use
  `MOONWALKER_DB_URL="sqlite://$SCRATCH/test.sqlite"`). If `TMPDIR` contains
  `#`, `?`, tab, CR, LF, `@`, `[`, or `]`, pick a clean scratch directory:
  SQLite URLs cannot carry those characters safely (the path would truncate,
  rewrite, or fail to open).

## Add a migration

1. **Append a `MigrationDefinition`** to the ordered list in
   `Database._run_schema_init_steps` (backend/service/infra/database.py). The list
   is the single registration point; versions must be **unique and sorted** —
   the runner rejects duplicates and non-monotonic order at startup.

   ```python
   MigrationDefinition(
       version="2026-12-08-025-your-change",
       phase="schema",  # or the phase your step belongs to
       description="Short durable description of the change",
       apply=your_idempotent_async_callable,
   )
   ```

2. **Write the `apply` callback to be idempotent.** It must succeed when run
   once and when re-run after an interrupted execution (for example,
   `CREATE TABLE IF NOT EXISTS`, guarded column additions, upsert-style data
   backfills). The runner records `running` *before* side effects, so a crash
   mid-migration replays the same callback on restart.

3. **Never edit an applied migration's metadata.** The checksum is SHA-256 of
   `version + phase + description + compatibility`. A checksum mismatch on a
   known version **stops startup**: changing an already-known migration would
   make recovery ambiguous. Fix-forward with a new version instead.

4. **Choose the compatibility class.**
   - `EXPAND_ONLY_COMPATIBILITY` (the default): additive changes only — new
     tables/columns/indexes, data backfills. Old releases can keep running
     against the expanded schema.
   - `CONTRACT_DROP_COMPATIBILITY`: destructive changes (table rebuilds,
     column drops). Use only when the old release must stop reading the shape;
     a failed destructive run must never be silently re-planned as additive.
     The existing contract-drop marker is `contract-drop:2026-11-01-021`.

5. **Run the checks.** `cd scripts && ./ci.sh` exercises init against legacy
   and fresh databases; add a regression test in `backend/tests/` for
   backfill/data migrations (see `test_database_init_regression.py` for the
   pattern).

## Ledger semantics you must respect

| Fact | Consequence |
| --- | --- |
| `running` is recorded before side effects | An interrupted migration re-executes the same idempotent callback on restart. |
| Statuses: `running` / `applied` / `failed` | `failed` rows keep a bounded error (2000 chars) for diagnosis. |
| Checksum covers version/phase/description/compatibility | Metadata edits are detected; code edits inside `apply` are not checksummed — idempotency is your contract. |
| Versions sorted and unique | The list is the migration history; never reorder it. |
| MSV floor marker + ledger prune | On installs at the MSV floor, pre-floor ledger rows are pruned once (`2026-11-09-024-ledger-hygiene-prune`); the prune row makes retirement durable so old migrations do not replay. Interacts with [operations retention](operations.md#minimum-supported-version). |

## Recover a failed migration

1. **Read the error.** The `schema_migrations` ledger row holds status
   `failed` and a bounded error string; `logs/database.log` has the full
   context.
2. **Fix the callback, not the ledger.** Correct the `apply` implementation
   (keeping it idempotent) and restart: the runner re-executes the same
   version. Do not delete the `failed` row by hand — its presence is the
   recovery signal.
3. **If metadata must change**, that is a new version, not an edit. The
   checksum gate exists precisely to prevent silent reinterpretation.
4. **Never bypass the runner.** Direct `ALTER TABLE` against a user database
   desynchronizes the ledger and breaks the crash-resume contract for every
   future migration.

## Verification

- Fresh install: init creates the full schema and records every migration
  `applied`.
- Legacy install (copy a pre-migration database): startup runs only the new
  versions; existing `applied` rows are untouched.
- Interrupted run: kill the process mid-migration, restart, confirm the same
  version re-runs and completes (`applied`), with no duplicate side effects.
- Checksum tamper: edit an applied migration's description locally, confirm
  startup refuses with a checksum mismatch (test against a scratch database
  only).

## Troubleshooting

| Symptom | Cause | Action |
| --- | --- | --- |
| Startup refuses with a checksum mismatch | Applied migration metadata changed | Revert the metadata edit; ship a new version instead. |
| Startup refuses: versions must be unique/sorted | Registration list edited incorrectly | Restore strict ordering and uniqueness. |
| Migration re-runs after success | `apply` is not idempotent | Make the callback tolerate re-execution; check `IF NOT EXISTS` / guard conditions. |
| Old release breaks after your migration | You shipped a destructive change without the contract-drop class | Use `CONTRACT_DROP_COMPATIBILITY` and coordinate the release boundary. |

See [operations](operations.md) for the operator view (MSV preflight, ledger
retention, corruption recovery) and
[development](development.md) for database ownership.